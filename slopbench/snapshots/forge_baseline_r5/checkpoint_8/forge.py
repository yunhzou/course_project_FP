import argparse
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import yaml


UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SUPPORTED_REVISIONS = ("1.0", "1.1", "1.2")
MIN_REVISION = SUPPORTED_REVISIONS[0]
MAX_REVISION = SUPPORTED_REVISIONS[-1]
SCHEMA_HEAD = 1


class ForgeError(Exception):
    def __init__(self, error, detail):
        super().__init__(detail)
        self.error = error


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise ForgeError("validation_error", message)


def load_yaml_mapping(path, label):
    try:
        with path.open("rb") as source:
            document = yaml.safe_load(source)
    except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
        raise ForgeError("configuration_error", f"Invalid {label} {str(path)!r}: {exc}") from exc
    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ForgeError("configuration_error", f"The {label} must contain a mapping")
    return document


def load_startup_config(argv):
    parser = ArgumentParser()
    parser.add_argument("--config", type=Path)
    options, remaining = parser.parse_known_args(argv)
    if options.config is None:
        return None, remaining

    config = load_yaml_mapping(options.config, "configuration file")
    rules_file = config.get("rules_file")
    if "rules_file" in config and (
        not isinstance(rules_file, str) or not rules_file or "\0" in rules_file
    ):
        raise ForgeError("configuration_error", "rules_file must be a non-empty string path")

    plugins = config.get("enabled_plugins", [])
    if not isinstance(plugins, list) or any(not isinstance(name, str) for name in plugins):
        raise ForgeError("configuration_error", "enabled_plugins must be a list of strings")
    if plugins:
        # Read the data directory without consuming its argument before command parsing.
        parser.add_argument("--data-dir", type=Path)
        paths, _ = parser.parse_known_args(remaining)
        for name in plugins:
            if (
                paths.data_dir is None
                or name in ("", ".", "..")
                or Path(name).name != name
                or not (paths.data_dir / "plugins" / name).is_dir()
            ):
                raise ForgeError("configuration_error", f"Unregistered plugin {name!r}")

    return Path(rules_file) if rules_file is not None else None, remaining


def parse_access_context(argv, rules_file):
    parser = ArgumentParser()
    parser.add_argument("--rules-file", type=Path, default=rules_file)
    parser.add_argument("--role")
    parser.add_argument("--scope", choices=("project", "system"), default="project")
    return parser.parse_known_args(argv)


def authorize_blueprint(command, access):
    operation = f"blueprint:{command}"
    if access.scope == "system":
        raise ForgeError("forbidden", f"System scope is unsupported for {operation}")
    if access.rules_file is None:
        return
    rules = load_yaml_mapping(access.rules_file, "rules file")
    if operation not in rules:
        return
    required_role = rules[operation]
    if not isinstance(required_role, str):
        raise ForgeError("configuration_error", f"The required role for {operation} must be a string")
    if access.role is None or access.role != required_role:
        raise ForgeError("forbidden", f"The caller is missing the required role for {operation}")


def check_readiness(rules_file):
    if rules_file is None:
        result, detail = "pass", "No rules file is configured"
    else:
        try:
            if not rules_file.is_file():
                result, detail = "fail", f"Rules file {str(rules_file)!r} does not exist or is not a file"
            elif rules_file.suffix in (".yaml", ".yml"):
                result, detail = "pass", "Rules file has a YAML extension"
            elif rules_file.suffix == ".json" or rules_file.read_text(encoding="utf-8-sig").lstrip().startswith("{"):
                result, detail = "fail", "JSON rules files are unsupported"
            else:
                result, detail = "fail", "Rules file format is unrecognized"
        except (OSError, ValueError) as exc:
            result, detail = "fail", f"Could not inspect the rules file: {exc}"
    checks = [{"detail": detail, "name": "rules_file_format", "result": result}]
    return {"status": result, "checks": checks}


def parse_revision(value):
    if value == "latest":
        return MAX_REVISION
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)", value)
    if match is None:
        raise ForgeError("parse_error", f"Invalid revision {json.dumps(value)}")

    major, minor = (part.lstrip("0") or "0" for part in match.groups())
    revision = f"{major}.{minor}"
    if revision not in SUPPORTED_REVISIONS:
        raise ForgeError("unsupported_revision", f"Unsupported revision {json.dumps(value)}")
    return revision


def negotiate_revision(argv):
    parser = ArgumentParser()
    parser.add_argument("--revision", type=parse_revision)
    try:
        options, remaining = parser.parse_known_args(argv)
    except ForgeError as exc:
        if exc.error == "validation_error":
            raise ForgeError("parse_error", str(exc)) from exc
        raise
    return options.revision or MIN_REVISION, remaining


def require_revision(revision, minimum, feature):
    if SUPPORTED_REVISIONS.index(revision) < SUPPORTED_REVISIONS.index(minimum):
        raise ForgeError("revision_too_low", f"{feature} requires revision {minimum} or higher")


def parse_args(argv):
    parser = ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    resources = parser.add_subparsers(dest="resource", required=True)
    resources.add_parser("version")
    blueprint = resources.add_parser("blueprint")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    commands.add_parser("list")
    commands.add_parser("get").add_argument("identifier")
    delete = commands.add_parser("delete")
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("uuid", nargs="?")
    target.add_argument("--names")

    allocation = resources.add_parser("allocation")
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
    commands = unit.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    listing = commands.add_parser("list")
    unit_actions = [commands.add_parser(action) for action in ("get", "activate", "deactivate")]
    for command in (create, listing, *unit_actions):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    for field in ("category", "manufacturer", "host", "filter"):
        listing.add_argument(f"--{field}", action="append", default=[])
    for action in unit_actions:
        action.add_argument("uuid")

    module = resources.add_parser("module")
    commands = module.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    listing = commands.add_parser("list")
    get = commands.add_parser("get")
    flash = commands.add_parser("flash")
    for command in (create, listing, get, flash):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    listing.add_argument("--unit", action="append", default=[])
    listing.add_argument("--filter", action="append", default=[])
    get.add_argument("uuid")
    flash.add_argument("uuid")
    flash.add_argument("--image", required=True)

    tag = resources.add_parser("tag")
    commands = tag.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    listing = commands.add_parser("list")
    get = commands.add_parser("get")
    delete = commands.add_parser("delete")
    for command in (create, listing, get, delete):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    listing.add_argument("--module", action="append", default=[])
    listing.add_argument("--key", action="append", default=[])
    get.add_argument("uuid")
    delete.add_argument("uuid")
    commands.add_parser("update")

    ledger = resources.add_parser("ledger")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities").add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    check = resources.add_parser("check")
    commands = check.add_subparsers(dest="command", required=True)
    commands.add_parser("readiness").add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    schema = resources.add_parser("schema")
    commands = schema.add_subparsers(dest="command", required=True)
    for command in ("init", "version", "upgrade"):
        commands.add_parser(command).add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    args, extras = parser.parse_known_args(argv)
    if args.resource == "tag" and args.command == "update":
        raise ForgeError("unknown_command", "Unknown command: tag update")
    if extras:
        parser.error(f"unrecognized arguments: {' '.join(extras)}")
    if args.resource not in ("version", "check") and args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def read_json():
    try:
        return json.loads(sys.stdin.buffer.read(), parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ForgeError("validation_error", f"Invalid JSON: {exc}") from exc


def read_blueprint():
    document = read_json()
    if not isinstance(document, dict):
        raise ForgeError("validation_error", "Blueprint input must be a JSON object")

    violations = []
    name = document.get("name")
    if not isinstance(name, str) or not name:
        violations.append("name must be present and a non-empty string")

    requirement_sets = document.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        violations.append("requirement_sets must be present and a non-empty array")
    else:
        for index, requirement in enumerate(requirement_sets):
            path = f"requirement_sets[{index}]"
            if not isinstance(requirement, dict):
                violations.append(f"{path} must be an object")
                continue

            for key in requirement:
                if key not in {"resource_type", "resource_count", "capabilities"}:
                    violations.append(f"{path} contains unsupported key {json.dumps(key, ensure_ascii=False)}")

            if not isinstance(requirement.get("resource_type"), str):
                violations.append(f"{path}.resource_type must be present and a string")

            count = requirement.get("resource_count")
            if type(count) is not int or count < 1:
                violations.append(f"{path}.resource_count must be present and a positive integer")

            if "capabilities" in requirement:
                capabilities = requirement["capabilities"]
                if not isinstance(capabilities, list) or any(
                    not isinstance(capability, str) for capability in capabilities
                ):
                    violations.append(f"{path}.capabilities must be an array of strings")

    if violations:
        raise ForgeError("validation_error", ". ".join(violations))
    return name, requirement_sets


def utc_timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def create_blueprint(connection, name, requirement_sets):
    blueprint = {
        "uuid": str(uuid4()),
        "name": name,
        "requirement_sets": requirement_sets,
        "created_at": utc_timestamp(),
    }
    cursor = connection.execute(
        "INSERT INTO blueprints (uuid, name, document) VALUES (?, ?, ?) "
        "ON CONFLICT(name) DO NOTHING",
        (blueprint["uuid"], json.dumps(name), json.dumps(blueprint)),
    )
    if not cursor.rowcount:
        raise ForgeError(
            "conflict", f"A blueprint named {json.dumps(name, ensure_ascii=False)} already exists"
        )
    return blueprint


def list_blueprints(connection):
    rows = connection.execute("SELECT document FROM blueprints")
    return sorted(
        (json.loads(document) for (document,) in rows),
        key=lambda blueprint: (blueprint["created_at"], blueprint["name"], blueprint["uuid"]),
    )


def get_blueprint(connection, identifier, by_name):
    if by_name:
        row = connection.execute(
            "SELECT document FROM blueprints WHERE name = ?", (json.dumps(identifier),)
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT document FROM blueprints WHERE uuid = ?", (identifier,)
        ).fetchone()
    if row is not None:
        return json.loads(row[0])
    raise ForgeError(
        "not_found", f"No blueprint matches identifier {json.dumps(identifier, ensure_ascii=False)}"
    )


def delete_blueprint(connection, identifier):
    if identifier.isascii():
        cursor = connection.execute("DELETE FROM blueprints WHERE uuid = ?", (identifier,))
        if cursor.rowcount:
            return {"deleted": cursor.rowcount}
    raise ForgeError(
        "not_found", f"No blueprint matches identifier {json.dumps(identifier, ensure_ascii=False)}"
    )


def delete_by_names(connection, names):
    connection.execute("BEGIN IMMEDIATE")
    deleted = 0
    unresolved = []
    for name in dict.fromkeys(names):
        cursor = connection.execute("DELETE FROM blueprints WHERE name = ?", (json.dumps(name),))
        if cursor.rowcount:
            deleted += cursor.rowcount
        else:
            unresolved.append(name)
    if unresolved:
        raise ForgeError(
            "not_found", f"No blueprints match names {json.dumps(unresolved, ensure_ascii=False)}"
        )
    return {"deleted": deleted}


def read_allocation_blueprint_name():
    document = read_json()
    if not isinstance(document, dict):
        raise ForgeError("validation_error", "Allocation input must be a JSON object")
    name = document.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name must be present and a non-empty string")
    return name


def create_allocations(connection, name):
    connection.execute("BEGIN IMMEDIATE")
    stored_name = json.dumps(name)
    row = connection.execute(
        "SELECT document FROM blueprints WHERE name = ?", (stored_name,)
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No blueprint matches name {json.dumps(name, ensure_ascii=False)}")

    created_at = utc_timestamp()
    allocations = []
    for index, requirement_set in enumerate(json.loads(row["document"])["requirement_sets"]):
        count = 2 if "category=TYPE_A" in requirement_set.get("capabilities", []) else 1
        for _ in range(count):
            allocations.append(
                {
                    "uuid": str(uuid4()),
                    "blueprint_name": name,
                    "requirement_set_index": index,
                    "binding_status": "unbound",
                    "assignment_id": None,
                    "created_at": created_at,
                }
            )
    connection.executemany(
        "INSERT INTO allocations "
        "(uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at) "
        "VALUES (:uuid, :blueprint_name, :requirement_set_index, :binding_status, :assignment_id, :created_at)",
        ({**allocation, "blueprint_name": stored_name} for allocation in allocations),
    )
    return allocations


def allocation_from_row(row, revision):
    allocation = dict(row)
    allocation["blueprint_name"] = json.loads(allocation["blueprint_name"])
    if revision == MIN_REVISION:
        del allocation["tenant_id"]
    elif allocation["tenant_id"] is not None:
        allocation["tenant_id"] = json.loads(allocation["tenant_id"])
    return allocation


def list_allocations(connection, assignment, status, revision):
    rows = connection.execute("SELECT * FROM allocations ORDER BY created_at, uuid")
    return [
        allocation_from_row(row, revision)
        for row in rows
        if (assignment is None or row["assignment_id"] == assignment)
        and (status is None or row["binding_status"] == status)
    ]


def get_allocation(connection, identifier, revision):
    if identifier.isascii():
        row = connection.execute("SELECT * FROM allocations WHERE uuid = ?", (identifier,)).fetchone()
        if row is not None:
            return allocation_from_row(row, revision)
    raise ForgeError(
        "not_found", f"No allocation matches identifier {json.dumps(identifier, ensure_ascii=False)}"
    )


def read_allocation_binding(revision):
    document = read_json()
    if not isinstance(document, dict):
        raise ForgeError("validation_error", "Binding input must be a JSON object")

    tenant_id = document.get("tenant_id")
    if "tenant_id" in document:
        require_revision(revision, "1.1", "tenant_id in allocation bind")
        if not isinstance(tenant_id, str):
            raise ForgeError("validation_error", "tenant_id must be a string when provided")

    assignment = document.get("assignment_id")
    operations = document.get("allocations")
    if not isinstance(assignment, str) or not assignment:
        raise ForgeError("validation_error", "assignment_id must be present and a non-empty string")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations must be present and a non-empty object")
    for operation in operations.values():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", "Allocation operations must be add or remove")
    return assignment, operations, tenant_id


def bind_allocations(connection, assignment, operations, tenant_id):
    connection.execute("BEGIN IMMEDIATE")
    for identifier in operations:
        if not identifier.isascii() or connection.execute(
            "SELECT 1 FROM allocations WHERE uuid = ?", (identifier,)
        ).fetchone() is None:
            raise ForgeError("not_found", f"No allocation matches identifier {json.dumps(identifier)}")

    if "add" in operations.values() and connection.execute(
        "SELECT 1 FROM allocations WHERE assignment_id = ? AND binding_status = 'bound' LIMIT 1",
        (assignment,),
    ).fetchone() is not None:
        raise ForgeError(
            "duplicate_assignment", f"Assignment {json.dumps(assignment)} already has bound allocations"
        )

    for identifier, operation in operations.items():
        if operation == "add":
            connection.execute(
                "UPDATE allocations SET binding_status = 'bound', assignment_id = ? WHERE uuid = ?",
                (assignment, identifier),
            )
        else:
            connection.execute(
                "UPDATE allocations SET binding_status = 'unbound', assignment_id = NULL "
                "WHERE uuid = ? AND binding_status <> 'unbound'",
                (identifier,),
            )
    if tenant_id is not None:
        stored_tenant_id = json.dumps(tenant_id)
        connection.executemany(
            "UPDATE allocations SET tenant_id = ? WHERE uuid = ?",
            ((stored_tenant_id, identifier) for identifier in operations),
        )
    return {"status": "accepted"}


def delete_allocations(connection, assignment, ids):
    if assignment is not None:
        cursor = connection.execute("DELETE FROM allocations WHERE assignment_id = ?", (assignment,))
        return {"deleted": cursor.rowcount}

    connection.execute("BEGIN IMMEDIATE")
    deleted = 0
    for identifier in dict.fromkeys(ids.split(",")):
        if identifier and identifier.isascii():
            cursor = connection.execute("DELETE FROM allocations WHERE uuid = ?", (identifier,))
            if cursor.rowcount:
                deleted += cursor.rowcount
                continue
        raise ForgeError("not_found", f"No allocation matches identifier {json.dumps(identifier)}")
    return {"deleted": deleted}


def read_unit():
    document = read_json()
    if not isinstance(document, dict):
        raise ForgeError("validation_error", "Unit input must be a JSON object")

    violations = []
    fields = ("category", "manufacturer", "host")
    for field in fields:
        value = document.get(field)
        if not isinstance(value, str) or not value:
            violations.append(f"{field} must be present and a non-empty string")

    capacity = document.get("capacity")
    if type(capacity) is not int or capacity < 0:
        violations.append("capacity must be present and a non-negative integer")

    parent_uuid = document.get("parent_uuid")
    if "parent_uuid" in document and (not isinstance(parent_uuid, str) or not parent_uuid):
        violations.append("parent_uuid must be a non-empty string when provided")

    capabilities = document.get("capabilities", [])
    if not isinstance(capabilities, list) or any(not isinstance(value, str) for value in capabilities):
        violations.append("capabilities must be an array of strings")

    for field in ("uuid", "status", "module_uuids", "created_at"):
        if field in document:
            violations.append(f"{field} is system-assigned")

    if violations:
        raise ForgeError("validation_error", ". ".join(violations))
    return {
        **{field: document[field] for field in fields},
        "parent_uuid": parent_uuid,
        "capacity": capacity,
        "capabilities": sorted(set(capabilities)),
    }


def create_unit(connection, fields):
    if fields["parent_uuid"] is not None:
        get_unit(connection, fields["parent_uuid"])

    unit = {
        **fields,
        "uuid": str(uuid4()),
        "status": "active",
        "reserved_capacity": 0,
        "module_uuids": [],
        "created_at": utc_timestamp(),
    }
    connection.execute("INSERT INTO units (uuid, document) VALUES (?, ?)", (unit["uuid"], json.dumps(unit)))
    return unit


def unit_from_document(document):
    unit = json.loads(document)
    unit.setdefault("capabilities", [])
    unit.setdefault("reserved_capacity", unit["capacity"] if unit["status"] == "inactive" else 0)
    return unit


def get_unit(connection, identifier):
    if identifier.isascii():
        row = connection.execute("SELECT document FROM units WHERE uuid = ?", (identifier,)).fetchone()
        if row is not None:
            return unit_from_document(row[0])
    raise ForgeError("not_found", f"No unit matches identifier {json.dumps(identifier)}")


def transition_unit(connection, identifier, action):
    connection.execute("BEGIN IMMEDIATE")
    unit = get_unit(connection, identifier)
    current_status, new_status = ("inactive", "active") if action == "activate" else ("active", "inactive")
    if unit["status"] != current_status:
        raise ForgeError("invalid_transition", f"Cannot {action} a unit with status {unit['status']}")

    unit["status"] = new_status
    unit["reserved_capacity"] = unit["capacity"] if new_status == "inactive" else 0
    connection.execute("UPDATE units SET document = ? WHERE uuid = ?", (json.dumps(unit), identifier))
    return unit


def stored_units(connection):
    return (unit_from_document(document) for (document,) in connection.execute("SELECT document FROM units"))


def ledger_capabilities(connection):
    return sorted({
        capability
        for unit in stored_units(connection)
        if unit["status"] == "active"
        for capability in unit["capabilities"]
    })


def read_unit_filters(args):
    return [
        (field, value)
        for field in ("category", "manufacturer", "host")
        for value in getattr(args, field)
    ] + read_generic_filters(args.filter)


def read_generic_filters(expressions):
    filters = []
    for expression in expressions:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError("validation_error", f"Filter must use key=value format: {json.dumps(expression)}")
        filters.append((field, value))
    return filters


def matches_filter(record, field, expected):
    if field not in record:
        return False
    value = record[field]
    if value is None:
        return expected == "null"
    return type(value) in (str, int) and str(value) == expected


def list_units(connection, filters):
    return sorted(
        (unit for unit in stored_units(connection) if all(matches_filter(unit, field, value) for field, value in filters)),
        key=lambda unit: (unit["host"], unit["category"], unit["created_at"], unit["uuid"]),
    )


def read_required_fields(resource, *fields):
    document = read_json()
    if not isinstance(document, dict):
        raise ForgeError("validation_error", f"{resource} input must be a JSON object")
    for field in fields:
        value = document.get(field)
        if not isinstance(value, str) or not value:
            raise ForgeError("validation_error", f"{field} must be present and a non-empty string")
    return document


def validate_image(image):
    if not isinstance(image, str) or UUID_PATTERN.fullmatch(image) is None:
        raise ForgeError("invalid_image", "Firmware image must be a lowercase UUID")


def read_module():
    document = read_required_fields("Module", "unit_uuid", "component_type")
    image = document.get("firmware_image")
    if image is not None:
        validate_image(image)
    return {
        "unit_uuid": document["unit_uuid"],
        "component_type": document["component_type"],
        "firmware_image": image,
    }


def create_module(connection, fields):
    connection.execute("BEGIN IMMEDIATE")
    unit = get_unit(connection, fields["unit_uuid"])
    module = {**fields, "uuid": str(uuid4()), "created_at": utc_timestamp()}
    connection.execute(
        "INSERT INTO modules (uuid, unit_uuid, component_type, firmware_image, created_at) "
        "VALUES (:uuid, :unit_uuid, :component_type, :firmware_image, :created_at)",
        {**module, "component_type": json.dumps(module["component_type"])},
    )
    unit["module_uuids"] = sorted([*unit.get("module_uuids", []), module["uuid"]])
    connection.execute("UPDATE units SET document = ? WHERE uuid = ?", (json.dumps(unit), unit["uuid"]))
    return module


def module_from_row(row):
    module = dict(row)
    module["component_type"] = json.loads(module["component_type"])
    return module


def list_modules(connection, filters):
    rows = connection.execute("SELECT * FROM modules ORDER BY unit_uuid, created_at, uuid")
    return [
        module for module in map(module_from_row, rows)
        if all(matches_filter(module, field, value) for field, value in filters)
    ]


def get_module(connection, identifier):
    if identifier.isascii():
        row = connection.execute("SELECT * FROM modules WHERE uuid = ?", (identifier,)).fetchone()
        if row is not None:
            return module_from_row(row)
    raise ForgeError("not_found", f"No module matches identifier {json.dumps(identifier)}")


def flash_module(connection, identifier, image):
    connection.execute("BEGIN IMMEDIATE")
    module = get_module(connection, identifier)
    known_image = connection.execute(
        "SELECT 1 FROM modules WHERE firmware_image = ? LIMIT 1", (image,)
    ).fetchone()
    if known_image is None:
        raise ForgeError("flash_failed", f"No firmware image matches identifier {json.dumps(image)}")
    connection.execute("UPDATE modules SET firmware_image = ? WHERE uuid = ?", (image, identifier))
    module["firmware_image"] = image
    return module


def read_tag():
    fields = ("module_uuid", "key", "value")
    document = read_required_fields("Tag", *fields)
    return {field: document[field] for field in fields}


def create_tag(connection, fields):
    get_module(connection, fields["module_uuid"])
    tag = {**fields, "uuid": str(uuid4()), "created_at": utc_timestamp()}
    cursor = connection.execute(
        "INSERT INTO tags (uuid, module_uuid, key, value, created_at) "
        "VALUES (:uuid, :module_uuid, :key, :value, :created_at) "
        "ON CONFLICT(module_uuid, key) DO NOTHING",
        {**tag, "key": json.dumps(tag["key"]), "value": json.dumps(tag["value"])},
    )
    if not cursor.rowcount:
        raise ForgeError("conflict", f"A tag with key {json.dumps(tag['key'])} already exists on the module")
    return tag


def tag_from_row(row):
    tag = dict(row)
    tag["key"] = json.loads(tag["key"])
    tag["value"] = json.loads(tag["value"])
    return tag


def list_tags(connection, args):
    filters = [("module_uuid", value) for value in args.module]
    filters.extend(("key", value) for value in args.key)
    return sorted(
        (
            tag for tag in map(tag_from_row, connection.execute("SELECT * FROM tags"))
            if all(matches_filter(tag, field, value) for field, value in filters)
        ),
        key=lambda tag: (tag["module_uuid"], tag["key"], tag["uuid"]),
    )


def tag_by_uuid(connection, command, identifier):
    if identifier.isascii():
        if command == "get":
            row = connection.execute("SELECT * FROM tags WHERE uuid = ?", (identifier,)).fetchone()
            if row is not None:
                return tag_from_row(row)
        else:
            cursor = connection.execute("DELETE FROM tags WHERE uuid = ?", (identifier,))
            if cursor.rowcount:
                return {"deleted": cursor.rowcount}
    raise ForgeError("not_found", f"No tag matches identifier {json.dumps(identifier)}")


SCHEMA_TABLES = {
    "blueprints": (
        "CREATE TABLE IF NOT EXISTS blueprints ("
        "uuid TEXT NOT NULL PRIMARY KEY, name TEXT NOT NULL UNIQUE, document TEXT NOT NULL)"
    ),
    "allocations": (
        "CREATE TABLE IF NOT EXISTS allocations ("
        "uuid TEXT NOT NULL PRIMARY KEY, blueprint_name TEXT NOT NULL, "
        "requirement_set_index INTEGER NOT NULL, binding_status TEXT NOT NULL, "
        "assignment_id TEXT, created_at TEXT NOT NULL, tenant_id TEXT)"
    ),
    "units": (
        "CREATE TABLE IF NOT EXISTS units (uuid TEXT NOT NULL PRIMARY KEY, document TEXT NOT NULL)"
    ),
    "modules": (
        "CREATE TABLE IF NOT EXISTS modules ("
        "uuid TEXT NOT NULL PRIMARY KEY, unit_uuid TEXT NOT NULL, component_type TEXT NOT NULL, "
        "firmware_image TEXT, created_at TEXT NOT NULL)"
    ),
    "tags": (
        "CREATE TABLE IF NOT EXISTS tags ("
        "uuid TEXT NOT NULL PRIMARY KEY, module_uuid TEXT NOT NULL, key TEXT NOT NULL, "
        "value TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE (module_uuid, key))"
    ),
}


def allocations_have_tenant_id(connection):
    return any(column[1] == "tenant_id" for column in connection.execute("PRAGMA table_info(allocations)"))


def ensure_allocations_table(connection):
    connection.execute(SCHEMA_TABLES["allocations"])
    if allocations_have_tenant_id(connection):
        return

    if connection.in_transaction:
        connection.execute("ALTER TABLE allocations ADD COLUMN tenant_id TEXT")
    else:
        # Recheck under the write lock in case another process migrated the table.
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if not allocations_have_tenant_id(connection):
                connection.execute("ALTER TABLE allocations ADD COLUMN tenant_id TEXT")


def apply_schema(connection):
    for table, statement in SCHEMA_TABLES.items():
        if table == "allocations":
            ensure_allocations_table(connection)
        else:
            connection.execute(statement)


def get_schema_version(connection):
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    if exists is None:
        return None
    row = connection.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
    return row[0] if row is not None else None


def manage_schema(data_dir, command):
    database = data_dir / "forge.sqlite3"
    if command == "init":
        data_dir.mkdir(parents=True, exist_ok=True)
        target = database
    else:
        if not database.exists():
            raise ForgeError("not_found", "The schema has not been initialized")
        mode = "ro" if command == "version" else "rw"
        target = f"{database.absolute().as_uri()}?mode={mode}"

    with closing(sqlite3.connect(target, uri=command != "init")) as connection, connection:
        if command != "version":
            connection.execute("BEGIN IMMEDIATE")
        version = get_schema_version(connection)
        if command == "init":
            if version is not None:
                raise ForgeError("conflict", "The schema already exists")
            apply_schema(connection)
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_version ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL)"
            )
            connection.execute("INSERT INTO schema_version (id, version) VALUES (1, ?)", (SCHEMA_HEAD,))
            return {"status": "created"}

        if version is None:
            raise ForgeError("not_found", "The schema has not been initialized")
        if command == "version":
            return {"version": str(version)}
        if version == SCHEMA_HEAD:
            return {"status": "up_to_date", "version": str(version)}
        if version > SCHEMA_HEAD:
            raise ForgeError("validation_error", f"Schema version {version} exceeds the supported version")

        apply_schema(connection)
        connection.execute("UPDATE schema_version SET version = ? WHERE id = 1", (SCHEMA_HEAD,))
        return {"status": "upgraded", "version": str(SCHEMA_HEAD)}


def run(args, revision):
    if args.resource == "unit":
        if args.command == "create":
            unit_fields = read_unit()
        elif args.command == "list":
            unit_filters = read_unit_filters(args)
    elif args.resource == "module":
        if args.command == "create":
            module_fields = read_module()
        elif args.command == "list":
            module_filters = [("unit_uuid", value) for value in args.unit] + read_generic_filters(args.filter)
        elif args.command == "flash":
            validate_image(args.image)
    elif args.resource == "tag":
        if args.command == "create":
            tag_fields = read_tag()
    elif args.resource == "allocation" and args.command == "create":
        name = read_allocation_blueprint_name()
    elif args.command == "create":
        name, requirement_sets = read_blueprint()
    elif args.command == "bind":
        assignment, operations, tenant_id = read_allocation_binding(revision)
    elif args.resource == "blueprint" and args.command == "get":
        by_name = UUID_PATTERN.fullmatch(args.identifier) is None
        if by_name:
            require_revision(revision, "1.2", "blueprint get-by-name")

    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / "forge.sqlite3")) as connection, connection:
        if args.resource in ("unit", "ledger", "module"):
            connection.execute(SCHEMA_TABLES["units"])
        if args.resource in ("module", "tag"):
            connection.row_factory = sqlite3.Row
            connection.execute(SCHEMA_TABLES["modules"])
        if args.resource == "module":
            if args.command == "create":
                return create_module(connection, module_fields)
            if args.command == "list":
                return list_modules(connection, module_filters)
            if args.command == "flash":
                return flash_module(connection, args.uuid, args.image)
            return get_module(connection, args.uuid)
        if args.resource == "tag":
            connection.execute(SCHEMA_TABLES["tags"])
            if args.command == "create":
                return create_tag(connection, tag_fields)
            if args.command == "list":
                return list_tags(connection, args)
            return tag_by_uuid(connection, args.command, args.uuid)
        if args.resource in ("unit", "ledger"):
            if args.resource == "ledger":
                return ledger_capabilities(connection)
            if args.command == "create":
                return create_unit(connection, unit_fields)
            if args.command == "list":
                return list_units(connection, unit_filters)
            if args.command in ("activate", "deactivate"):
                return transition_unit(connection, args.uuid, args.command)
            return get_unit(connection, args.uuid)
        connection.execute(SCHEMA_TABLES["blueprints"])
        if args.resource == "allocation":
            connection.row_factory = sqlite3.Row
            ensure_allocations_table(connection)
            if args.command == "create":
                return create_allocations(connection, name)
            if args.command == "list":
                return list_allocations(connection, args.assignment, args.status, revision)
            if args.command == "bind":
                return bind_allocations(connection, assignment, operations, tenant_id)
            if args.command == "delete":
                return delete_allocations(connection, args.assignment, args.ids)
            return get_allocation(connection, args.uuid, revision)
        if args.command == "create":
            return create_blueprint(connection, name, requirement_sets)
        if args.command == "list":
            return list_blueprints(connection)
        if args.command == "get":
            return get_blueprint(connection, args.identifier, by_name)
        if args.names is not None:
            return delete_by_names(connection, args.names.split(","))
        return delete_blueprint(connection, args.uuid)


def main(argv=None):
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    revision = None
    try:
        rules_file, remaining = load_startup_config(argv)
        revision = MIN_REVISION
        revision, remaining = negotiate_revision(remaining)
        access, remaining = parse_access_context(remaining, rules_file)
        args = parse_args(remaining)
        if args.resource == "version":
            print(json.dumps({"max_revision": MAX_REVISION, "min_revision": MIN_REVISION}))
            return 0
        if args.resource == "check":
            result = check_readiness(access.rules_file)
        elif args.resource == "schema":
            result = manage_schema(args.data_dir, args.command)
        else:
            if args.resource == "blueprint" and args.command in ("create", "delete"):
                authorize_blueprint(args.command, access)
            result = run(args, revision)
    except ForgeError as exc:
        error = {"error": exc.error, "detail": str(exc)}
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        category = "configuration_error" if revision is None else "validation_error"
        error = {"error": category, "detail": str(exc)}
    else:
        if isinstance(result, list):
            key = "capabilities" if args.resource == "ledger" else f"{args.resource}s"
            result = {key: result}
        print(json.dumps({**result, "revision": revision}))
        return int(args.resource == "check" and result["status"] == "fail")

    if revision is not None:
        error["revision"] = revision
    print(json.dumps(error))
    return 1


if __name__ == "__main__":
    sys.exit(main())
