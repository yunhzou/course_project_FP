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


REQUIREMENT_KEYS = {"resource_type", "resource_count", "capabilities"}
UNIT_STRING_FIELDS = ("category", "manufacturer", "host")
UNIT_ASSIGNED_FIELDS = ("uuid", "status", "module_uuids", "created_at")
LOWERCASE_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
REVISION_FORMAT = re.compile(r"([0-9]+)\.([0-9]+)")
MIN_REVISION = (1, 0)
MAX_REVISION = (1, 2)
TENANT_ID_REVISION = (1, 1)
BLUEPRINT_NAME_REVISION = (1, 2)
SCHEMA_HEAD = 1
DATABASE_NAME = "forge.sqlite3"


class ForgeError(Exception):
    def __init__(self, category, detail):
        super().__init__(detail)
        self.category = category


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise ForgeError("validation_error", message)


def read_yaml_mapping(path, label):
    try:
        document = yaml.safe_load(path.read_bytes())
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as error:
        raise ForgeError("configuration_error", f"Cannot load {label} {path}: {error}") from error

    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ForgeError("configuration_error", f"{label} must contain a YAML mapping")
    return document


def load_startup_configuration(argv):
    parser = ArgumentParser()
    parser.add_argument("--config", type=Path)
    args, argv = parser.parse_known_args(argv)
    if args.config is None:
        return None, argv

    config = read_yaml_mapping(args.config, "configuration file")
    rules_file = None
    if "rules_file" in config:
        value = config["rules_file"]
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ForgeError("configuration_error", "rules_file must be a non-empty string path")
        rules_file = Path(value)

    plugins = config.get("enabled_plugins", [])
    if not isinstance(plugins, list) or any(not isinstance(name, str) for name in plugins):
        raise ForgeError("configuration_error", "enabled_plugins must be a list of strings")
    if plugins:
        data_dir_parser = ArgumentParser()
        data_dir_parser.add_argument("--data-dir", type=Path)
        data_args, _ = data_dir_parser.parse_known_args(argv)
        plugin_dir = data_args.data_dir / "plugins" if data_args.data_dir is not None else None
        for name in plugins:
            if not is_registered_plugin(plugin_dir, name):
                raise ForgeError("configuration_error", f"Unregistered plugin: {name!r}")

    return rules_file, argv


def is_registered_plugin(plugin_dir, name):
    if plugin_dir is None or Path(name).name != name or name in ("", "..") or "\x00" in name:
        return False
    try:
        return (plugin_dir / name).is_dir()
    except OSError:
        return False


def format_revision(revision):
    major, minor = revision
    return f"{major}.{minor}"


def negotiate_revision(argv):
    # Read the global flag before parsing the command so even argument errors
    # can report the negotiated revision.
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--revision", action="append", default=[])
    try:
        args, command_args = parser.parse_known_args(argv)
    except argparse.ArgumentError as error:
        raise ForgeError("parse_error", str(error)) from error

    revision = MIN_REVISION
    for value in args.revision:
        if value == "latest":
            revision = MAX_REVISION
            continue

        match = REVISION_FORMAT.fullmatch(value)
        if match is None:
            raise ForgeError("parse_error", f"Invalid revision: {value!r}")
        major, minor = (component.lstrip("0") or "0" for component in match.groups())
        # All supported components have one digit after normalization.
        if len(major) == len(minor) == 1:
            revision = int(major), int(minor)
            if MIN_REVISION <= revision <= MAX_REVISION:
                continue
        raise ForgeError("unsupported_revision", f"Unsupported revision: {value!r}")

    return revision, command_args


def require_revision(revision, minimum, feature):
    if revision < minimum:
        raise ForgeError("revision_too_low", f"{feature} requires revision {format_revision(minimum)}")


def parse_args(argv, configured_rules_file):
    access_parser = ArgumentParser()
    access_parser.add_argument("--rules-file", type=Path, default=configured_rules_file)
    access_parser.add_argument("--role")
    access_parser.add_argument("--scope", choices=("project", "system"), default="project")
    access_args, argv = access_parser.parse_known_args(argv)

    parser = ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    resources = parser.add_subparsers(dest="resource", required=True)
    version = resources.add_parser("version")
    version.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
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
    bind.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    delete = commands.add_parser("delete")
    delete.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("--assignment")
    target.add_argument("--ids")

    unit = resources.add_parser("unit")
    commands = unit.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    listing = commands.add_parser("list")
    for field in UNIT_STRING_FIELDS:
        listing.add_argument(f"--{field}", action="append", default=[])
    listing.add_argument("--filter", action="append", default=[])
    for command in ("get", "activate", "deactivate"):
        commands.add_parser(command).add_argument("uuid")

    module = resources.add_parser("module")
    commands = module.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    listing = commands.add_parser("list")
    listing.add_argument("--unit", action="append", default=[])
    listing.add_argument("--filter", action="append", default=[])
    commands.add_parser("get").add_argument("uuid")
    flash = commands.add_parser("flash")
    flash.add_argument("uuid")
    flash.add_argument("--image", required=True)

    tag = resources.add_parser("tag")
    commands = tag.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    listing = commands.add_parser("list")
    listing.add_argument("--module")
    listing.add_argument("--key")
    for command in ("get", "delete"):
        commands.add_parser(command).add_argument("uuid")
    commands.add_parser("update")

    ledger = resources.add_parser("ledger")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities")

    check = resources.add_parser("check")
    commands = check.add_subparsers(dest="command", required=True)
    commands.add_parser("readiness").add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    schema = resources.add_parser("schema")
    commands = schema.add_subparsers(dest="command", required=True)
    for command in ("init", "version", "upgrade"):
        commands.add_parser(command).add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    args, extras = parser.parse_known_args(argv, namespace=access_args)
    if args.resource == "tag" and args.command == "update":
        raise ForgeError("unknown_command", "Unknown command: tag update")
    if extras:
        parser.error(f"unrecognized arguments: {' '.join(extras)}")
    if args.resource not in ("version", "check") and args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def authorize_blueprint(args):
    operation = f"blueprint:{args.command}"
    if args.scope == "system":
        raise ForgeError("forbidden", f"System scope is unsupported for {operation}")
    if args.rules_file is None:
        return

    rules = read_yaml_mapping(args.rules_file, "rules file")
    if operation not in rules:
        return
    required_role = rules[operation]
    if not isinstance(required_role, str):
        raise ForgeError("configuration_error", f"The required role for {operation} must be a string")
    if args.role != required_role:
        raise ForgeError("forbidden", f"{operation} requires role {required_role!r}")


def check_rules_file_format(path):
    if path is None:
        return "pass", "No rules file configured"
    try:
        if not path.is_file():
            return "fail", f"Rules file does not exist: {path}"
        if path.suffix in (".yaml", ".yml"):
            return "pass", "Rules file format is YAML"
        if path.suffix == ".json" or path.read_text(encoding="utf-8-sig").lstrip().startswith("{"):
            return "fail", "Rules file format is JSON"
    except (OSError, ValueError) as error:
        return "fail", f"Cannot inspect rules file {path}: {error}"
    return "fail", "Rules file format is unrecognized"


def check_readiness(rules_file):
    result, detail = check_rules_file_format(rules_file)
    checks = [{"detail": detail, "name": "rules_file_format", "result": result}]
    return {"status": "pass" if all(check["result"] == "pass" for check in checks) else "fail", "checks": checks}


def reject_json_constant(token):
    raise ValueError(f"{token} is not a valid JSON value")


def read_json_object():
    try:
        document = sys.stdin.buffer.read().decode("utf-8-sig")
        data = json.loads(document, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON: {error}") from error

    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Input must be a JSON object")
    return data


def read_blueprint():
    data = read_json_object()
    errors = []
    name = data.get("name")
    if not isinstance(name, str) or not name:
        errors.append("name must be present and a non-empty string")

    requirement_sets = data.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        errors.append("requirement_sets must be present and a non-empty array")
    else:
        for index, requirements in enumerate(requirement_sets):
            path = f"requirement_sets[{index}]"
            if not isinstance(requirements, dict):
                errors.append(f"{path} must be an object")
                continue

            unsupported = sorted(requirements.keys() - REQUIREMENT_KEYS)
            if unsupported:
                keys = json.dumps(unsupported, ensure_ascii=False)
                errors.append(f"{path} contains unsupported keys: {keys}")

            if not isinstance(requirements.get("resource_type"), str):
                errors.append(f"{path}.resource_type must be present and a string")

            count = requirements.get("resource_count")
            if type(count) is not int or count < 1:
                errors.append(f"{path}.resource_count must be present and a positive integer")

            if "capabilities" in requirements:
                capabilities = requirements["capabilities"]
                if not isinstance(capabilities, list) or any(
                    not isinstance(capability, str) for capability in capabilities
                ):
                    errors.append(f"{path}.capabilities must be an array of strings")

    if errors:
        raise ForgeError("validation_error", "; ".join(errors))

    return {"name": name, "requirement_sets": requirement_sets}


def created_at():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def create_blueprint(database, fields):
    # JSON encoding keeps name equality exact for every string accepted from JSON.
    name_key = json.dumps(fields["name"])
    with database:
        database.execute("BEGIN IMMEDIATE")
        if database.execute("SELECT 1 FROM blueprints WHERE name = ?", (name_key,)).fetchone():
            name = json.dumps(fields["name"], ensure_ascii=False)
            raise ForgeError("conflict", f"Blueprint name already exists: {name}")

        blueprint = {
            "uuid": str(uuid4()),
            **fields,
            "created_at": created_at(),
        }
        database.execute(
            "INSERT INTO blueprints (uuid, name, body) VALUES (?, ?, ?)",
            (blueprint["uuid"], name_key, json.dumps(blueprint)),
        )
    return blueprint


def delete_by_names(database, names):
    with database:
        database.execute("BEGIN IMMEDIATE")
        unresolved = []
        matched = []
        for name in dict.fromkeys(names.split(",")):
            name_key = json.dumps(name)
            if database.execute("SELECT 1 FROM blueprints WHERE name = ?", (name_key,)).fetchone():
                matched.append((name_key,))
            else:
                unresolved.append(name)
        if unresolved:
            missing = json.dumps(unresolved, ensure_ascii=False)
            raise ForgeError("not_found", f"Blueprint names not found: {missing}")
        database.executemany("DELETE FROM blueprints WHERE name = ?", matched)
    return {"deleted": len(matched)}


def identifier_not_found(identifier):
    return ForgeError("not_found", f"Blueprint UUID not found: {identifier}")


def get_blueprint(database, identifier, by_name):
    if by_name:
        name_key = json.dumps(identifier)
        row = database.execute("SELECT body FROM blueprints WHERE name = ?", (name_key,)).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Blueprint name not found: {name_key}")
    else:
        row = database.execute("SELECT body FROM blueprints WHERE uuid = ?", (identifier,)).fetchone()
        if row is None:
            raise identifier_not_found(identifier)
    return json.loads(row[0])


def read_blueprint_name():
    name = read_json_object().get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name must be present and a non-empty string")
    return name


def create_allocations(database, blueprint_name):
    name_key = json.dumps(blueprint_name)
    with database:
        database.execute("BEGIN IMMEDIATE")
        row = database.execute("SELECT body FROM blueprints WHERE name = ?", (name_key,)).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Blueprint name not found: {name_key}")

        timestamp = created_at()
        allocations = []
        for index, requirements in enumerate(json.loads(row[0])["requirement_sets"]):
            quantity = 2 if "category=TYPE_A" in requirements.get("capabilities", []) else 1
            for _ in range(quantity):
                allocations.append({
                    "uuid": str(uuid4()),
                    "blueprint_name": blueprint_name,
                    "requirement_set_index": index,
                    "binding_status": "unbound",
                    "assignment_id": None,
                    "created_at": timestamp,
                })
        database.executemany(
            "INSERT INTO allocations (uuid, body) VALUES (?, ?)",
            ((allocation["uuid"], json.dumps(allocation)) for allocation in allocations),
        )
    return allocations


def read_allocation_binding(revision):
    data = read_json_object()
    tenant_id = data.get("tenant_id")
    if "tenant_id" in data:
        require_revision(revision, TENANT_ID_REVISION, "tenant_id in allocation bind")
        if not isinstance(tenant_id, str):
            raise ForgeError("validation_error", "tenant_id must be a string")

    assignment_id = data.get("assignment_id")
    operations = data.get("allocations")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id must be present and a non-empty string")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations must be present and a non-empty object")

    for identifier, operation in operations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Invalid operation for allocation UUID: {identifier}")
    return assignment_id, operations, tenant_id


def allocation_body(database, identifier):
    if identifier and identifier.isascii():
        row = database.execute("SELECT body FROM allocations WHERE uuid = ?", (identifier,)).fetchone()
        if row is not None:
            return row[0]
    raise ForgeError("not_found", f"Allocation UUID not found: {identifier}")


def allocations_with_assignment(database, assignment_id):
    for (body,) in database.execute("SELECT body FROM allocations"):
        allocation = json.loads(body)
        if allocation["assignment_id"] == assignment_id:
            yield allocation


def bind_allocations(database, assignment_id, operations, tenant_id):
    with database:
        database.execute("BEGIN IMMEDIATE")
        allocations = {
            identifier: json.loads(allocation_body(database, identifier))
            for identifier in operations
        }
        if "add" in operations.values() and any(
            allocation["binding_status"] == "bound"
            for allocation in allocations_with_assignment(database, assignment_id)
        ):
            raise ForgeError("duplicate_assignment", f"Assignment already has bound allocations: {assignment_id}")

        updates = []
        for identifier, operation in operations.items():
            allocation = allocations[identifier]
            if operation == "add":
                allocation["binding_status"] = "bound"
                allocation["assignment_id"] = assignment_id
            elif allocation["binding_status"] != "unbound":
                allocation["binding_status"] = "unbound"
                allocation["assignment_id"] = None
            elif tenant_id is None:
                continue
            if tenant_id is not None:
                allocation["tenant_id"] = tenant_id
            updates.append((json.dumps(allocation), identifier))
        database.executemany("UPDATE allocations SET body = ? WHERE uuid = ?", updates)
    return {"status": "accepted"}


def delete_allocations(database, assignment_id, ids):
    with database:
        database.execute("BEGIN IMMEDIATE")
        if assignment_id is not None:
            identifiers = [
                allocation["uuid"]
                for allocation in allocations_with_assignment(database, assignment_id)
            ]
        else:
            identifiers = dict.fromkeys(ids.split(","))
            for identifier in identifiers:
                allocation_body(database, identifier)
        database.executemany(
            "DELETE FROM allocations WHERE uuid = ?",
            ((identifier,) for identifier in identifiers),
        )
    return {"deleted": len(identifiers)}


def allocation_response(allocation, revision):
    if revision >= TENANT_ID_REVISION:
        allocation.setdefault("tenant_id", None)
    else:
        allocation.pop("tenant_id", None)
    return allocation


def ensure_allocations_table(database):
    database.execute(
        """CREATE TABLE IF NOT EXISTS allocations (
            uuid TEXT PRIMARY KEY NOT NULL,
            body TEXT NOT NULL
        )"""
    )


def run_allocation(database, args, fields, revision):
    ensure_allocations_table(database)
    if args.command == "create":
        return create_allocations(database, fields)
    if args.command == "bind":
        return bind_allocations(database, *fields)
    if args.command == "delete":
        return delete_allocations(database, args.assignment, args.ids)
    if args.command == "list":
        rows = database.execute("SELECT body FROM allocations")
        allocations = (json.loads(body) for (body,) in rows)
        return sorted(
            (
                allocation_response(allocation, revision) for allocation in allocations
                if (args.assignment is None or allocation["assignment_id"] == args.assignment)
                and (args.status is None or allocation["binding_status"] == args.status)
            ),
            key=lambda allocation: (allocation["created_at"], allocation["uuid"]),
        )

    allocation = json.loads(allocation_body(database, args.uuid))
    return allocation_response(allocation, revision)


def read_unit():
    data = read_json_object()
    errors = []
    for field in UNIT_STRING_FIELDS:
        value = data.get(field)
        if not isinstance(value, str) or not value:
            errors.append(f"{field} must be present and a non-empty string")

    capacity = data.get("capacity")
    if type(capacity) is not int or capacity < 0:
        errors.append("capacity must be present and a non-negative integer")

    capabilities = data.get("capabilities", [])
    if not isinstance(capabilities, list) or any(
        not isinstance(capability, str) for capability in capabilities
    ):
        errors.append("capabilities must be an array of strings")

    parent_uuid = data.get("parent_uuid")
    if "parent_uuid" in data and (not isinstance(parent_uuid, str) or not parent_uuid):
        errors.append("parent_uuid must be a non-empty string")

    for field in UNIT_ASSIGNED_FIELDS:
        if field in data:
            errors.append(f"{field} is system-assigned")

    if errors:
        raise ForgeError("validation_error", "; ".join(errors))

    return {
        **{field: data[field] for field in UNIT_STRING_FIELDS},
        "parent_uuid": parent_uuid,
        "capacity": capacity,
        "capabilities": sorted(set(capabilities)),
    }


def decode_unit(body):
    unit = json.loads(body)
    unit.setdefault("capabilities", [])
    unit.setdefault("reserved_capacity", unit["capacity"] if unit["status"] == "inactive" else 0)
    return unit


def get_unit(database, identifier):
    if identifier.isascii():
        row = database.execute("SELECT body FROM units WHERE uuid = ?", (identifier,)).fetchone()
        if row is not None:
            return decode_unit(row[0])
    raise ForgeError("not_found", f"Unit UUID not found: {identifier}")


def create_unit(database, fields):
    with database:
        database.execute("BEGIN IMMEDIATE")
        if fields["parent_uuid"] is not None:
            get_unit(database, fields["parent_uuid"])

        unit = {
            "uuid": str(uuid4()),
            **fields,
            "status": "active",
            "reserved_capacity": 0,
            "module_uuids": [],
            "created_at": created_at(),
        }
        database.execute(
            "INSERT INTO units (uuid, body) VALUES (?, ?)",
            (unit["uuid"], json.dumps(unit)),
        )
    return unit


def transition_unit(database, identifier, command):
    current_status, next_status = ("inactive", "active") if command == "activate" else ("active", "inactive")
    with database:
        database.execute("BEGIN IMMEDIATE")
        unit = get_unit(database, identifier)
        if unit["status"] != current_status:
            raise ForgeError("invalid_transition", f"Cannot {command} unit {identifier} with status {unit['status']}")

        unit["status"] = next_status
        unit["reserved_capacity"] = unit["capacity"] if next_status == "inactive" else 0
        database.execute("UPDATE units SET body = ? WHERE uuid = ?", (json.dumps(unit), identifier))
    return unit


def read_unit_filters(args):
    filters = [
        (field, value)
        for field in UNIT_STRING_FIELDS
        for value in getattr(args, field)
    ]
    return filters + read_generic_filters(args.filter)


def read_generic_filters(expressions):
    filters = []
    for expression in expressions:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError("validation_error", f"Invalid filter (expected key=value): {expression}")
        filters.append((field, value))
    return filters


def field_matches(record, field, expected):
    if field not in record:
        return False
    value = record[field]
    if value is None:
        return expected == "null"
    if type(value) is int:
        return str(value) == expected
    return isinstance(value, str) and value == expected


def ensure_units_table(database):
    database.execute(
        """CREATE TABLE IF NOT EXISTS units (
            uuid TEXT PRIMARY KEY NOT NULL,
            body TEXT NOT NULL
        )"""
    )


def run_unit(database, args, fields):
    ensure_units_table(database)
    if args.command == "create":
        return create_unit(database, fields)
    if args.command == "get":
        return get_unit(database, args.uuid)
    if args.command in ("activate", "deactivate"):
        return transition_unit(database, args.uuid, args.command)

    rows = database.execute("SELECT body FROM units")
    units = (decode_unit(body) for (body,) in rows)
    if args.resource == "ledger":
        return sorted({
            capability
            for unit in units if unit["status"] == "active"
            for capability in unit["capabilities"]
        })
    return sorted(
        (unit for unit in units if all(field_matches(unit, field, value) for field, value in fields)),
        key=lambda unit: (unit["host"], unit["category"], unit["created_at"], unit["uuid"]),
    )


def required_strings(data, *fields):
    for field in fields:
        value = data.get(field)
        if not isinstance(value, str) or not value:
            raise ForgeError("validation_error", f"{field} must be present and a non-empty string")
    return {field: data[field] for field in fields}


def validate_image(image):
    if not isinstance(image, str) or LOWERCASE_UUID.fullmatch(image) is None:
        raise ForgeError("invalid_image", "Firmware image must be a lowercase hexadecimal UUID")


def read_module():
    data = read_json_object()
    fields = required_strings(data, "unit_uuid", "component_type")
    image = data.get("firmware_image")
    if image is not None:
        validate_image(image)
    return {**fields, "firmware_image": image}


def ensure_modules_table(database):
    database.execute(
        """CREATE TABLE IF NOT EXISTS modules (
            uuid TEXT PRIMARY KEY NOT NULL,
            unit_uuid TEXT NOT NULL,
            component_type TEXT NOT NULL,
            firmware_image TEXT,
            created_at TEXT NOT NULL
        )"""
    )


def decode_module(row):
    identifier, unit_uuid, component_type, image, timestamp = row
    return {
        "uuid": identifier,
        "unit_uuid": unit_uuid,
        "component_type": json.loads(component_type),
        "firmware_image": image,
        "created_at": timestamp,
    }


def get_module(database, identifier):
    if identifier.isascii():
        row = database.execute(
            "SELECT uuid, unit_uuid, component_type, firmware_image, created_at FROM modules WHERE uuid = ?",
            (identifier,),
        ).fetchone()
        if row is not None:
            return decode_module(row)
    raise ForgeError("not_found", f"Module UUID not found: {identifier}")


def create_module(database, fields):
    ensure_units_table(database)
    with database:
        database.execute("BEGIN IMMEDIATE")
        unit = get_unit(database, fields["unit_uuid"])
        module = {"uuid": str(uuid4()), **fields, "created_at": created_at()}
        # JSON encoding preserves strings that SQLite cannot store directly, such as lone surrogates.
        database.execute(
            """INSERT INTO modules (uuid, unit_uuid, component_type, firmware_image, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                module["uuid"], module["unit_uuid"], json.dumps(module["component_type"]),
                module["firmware_image"], module["created_at"],
            ),
        )
        unit["module_uuids"] = sorted([*unit.get("module_uuids", []), module["uuid"]])
        database.execute("UPDATE units SET body = ? WHERE uuid = ?", (json.dumps(unit), unit["uuid"]))
    return module


def flash_module(database, identifier, image):
    with database:
        database.execute("BEGIN IMMEDIATE")
        module = get_module(database, identifier)
        if database.execute("SELECT 1 FROM modules WHERE firmware_image = ? LIMIT 1", (image,)).fetchone() is None:
            raise ForgeError("flash_failed", f"Firmware image not found: {image}")
        database.execute("UPDATE modules SET firmware_image = ? WHERE uuid = ?", (image, identifier))
        module["firmware_image"] = image
    return module


def run_module(database, args, fields):
    ensure_modules_table(database)
    if args.command == "create":
        return create_module(database, fields)
    if args.command == "get":
        return get_module(database, args.uuid)
    if args.command == "flash":
        return flash_module(database, args.uuid, args.image)

    rows = database.execute(
        """SELECT uuid, unit_uuid, component_type, firmware_image, created_at FROM modules
           ORDER BY unit_uuid, created_at, uuid"""
    )
    return [
        module for module in map(decode_module, rows)
        if all(field_matches(module, field, value) for field, value in fields)
    ]


def create_tag(database, fields):
    ensure_modules_table(database)
    with database:
        database.execute("BEGIN IMMEDIATE")
        get_module(database, fields["module_uuid"])
        tag = {"uuid": str(uuid4()), **fields, "created_at": created_at()}
        insertion = database.execute(
            """INSERT INTO tags (uuid, module_uuid, tag_key, body) VALUES (?, ?, ?, ?)
               ON CONFLICT (module_uuid, tag_key) DO NOTHING""",
            (tag["uuid"], tag["module_uuid"], json.dumps(tag["key"]), json.dumps(tag)),
        )
        if insertion.rowcount == 0:
            raise ForgeError("conflict", f"Tag key already exists on module {tag['module_uuid']}: {tag['key']}")
    return tag


def ensure_tags_table(database):
    database.execute(
        """CREATE TABLE IF NOT EXISTS tags (
            uuid TEXT PRIMARY KEY NOT NULL,
            module_uuid TEXT NOT NULL,
            tag_key TEXT NOT NULL,
            body TEXT NOT NULL,
            UNIQUE (module_uuid, tag_key)
        )"""
    )


def run_tag(database, args, fields):
    ensure_tags_table(database)
    if args.command == "create":
        return create_tag(database, fields)
    if args.command == "list":
        rows = database.execute("SELECT body FROM tags")
        tags = (json.loads(body) for (body,) in rows)
        return sorted(
            (
                tag for tag in tags
                if (args.module is None or tag["module_uuid"] == args.module)
                and (args.key is None or tag["key"] == args.key)
            ),
            key=lambda tag: (tag["module_uuid"], tag["key"], tag["uuid"]),
        )

    if args.uuid.isascii():
        if args.command == "get":
            row = database.execute("SELECT body FROM tags WHERE uuid = ?", (args.uuid,)).fetchone()
            if row is not None:
                return json.loads(row[0])
        else:
            with database:
                deletion = database.execute("DELETE FROM tags WHERE uuid = ?", (args.uuid,))
                if deletion.rowcount:
                    return {"deleted": 1}
    raise ForgeError("not_found", f"Tag UUID not found: {args.uuid}")


def ensure_blueprints_table(database):
    database.execute(
        """CREATE TABLE IF NOT EXISTS blueprints (
            uuid TEXT PRIMARY KEY NOT NULL,
            name TEXT UNIQUE NOT NULL,
            body TEXT NOT NULL
        )"""
    )


def ensure_schema_tables(database):
    ensure_blueprints_table(database)
    ensure_allocations_table(database)
    ensure_units_table(database)
    ensure_modules_table(database)
    ensure_tags_table(database)


def stored_schema_version(database):
    table = database.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    if table is None:
        return None
    row = database.execute("SELECT version FROM schema_version").fetchone()
    return row[0] if row is not None else None


def run_schema(args):
    path = args.data_dir / DATABASE_NAME
    missing = ForgeError("not_found", "Schema has not been initialized")
    if args.command == "init":
        args.data_dir.mkdir(parents=True, exist_ok=True)
        database_uri = f"{path.absolute().as_uri()}?mode=rwc"
    else:
        if not path.is_file():
            raise missing
        mode = "ro" if args.command == "version" else "rw"
        database_uri = f"{path.absolute().as_uri()}?mode={mode}"

    with closing(sqlite3.connect(database_uri, uri=True, timeout=30)) as database, database:
        database.execute("BEGIN" if args.command == "version" else "BEGIN IMMEDIATE")
        version = stored_schema_version(database)
        if args.command == "init":
            if version is not None:
                raise ForgeError("conflict", "Schema already exists")
            ensure_schema_tables(database)
            database.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            database.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_HEAD,))
            return {"status": "created"}

        if version is None:
            raise missing
        if type(version) is not int:
            raise ForgeError("validation_error", f"Invalid stored schema version: {version!r}")
        if args.command == "version":
            if version < 1:
                raise ForgeError("validation_error", f"Invalid stored schema version: {version}")
            return {"version": str(version)}
        if version == SCHEMA_HEAD:
            return {"status": "up_to_date", "version": str(version)}
        if version > SCHEMA_HEAD:
            raise ForgeError("conflict", f"Schema version {version} is newer than supported version {SCHEMA_HEAD}")

        ensure_schema_tables(database)
        database.execute("UPDATE schema_version SET version = ?", (SCHEMA_HEAD,))
        return {"status": "upgraded", "version": str(SCHEMA_HEAD)}


def run(args, revision):
    if args.resource == "check":
        return check_readiness(args.rules_file)
    if args.resource == "schema":
        return run_schema(args)
    if args.resource == "blueprint" and args.command in ("create", "delete"):
        authorize_blueprint(args)

    fields = None
    if args.resource == "unit":
        if args.command == "create":
            fields = read_unit()
        elif args.command == "list":
            fields = read_unit_filters(args)
    elif args.resource == "module":
        if args.command == "create":
            fields = read_module()
        elif args.command == "list":
            fields = [("unit_uuid", value) for value in args.unit] + read_generic_filters(args.filter)
        elif args.command == "flash":
            validate_image(args.image)
    elif args.resource == "tag" and args.command == "create":
        fields = required_strings(read_json_object(), "module_uuid", "key", "value")
    elif args.command == "create":
        fields = read_blueprint_name() if args.resource == "allocation" else read_blueprint()
    elif args.command == "bind":
        fields = read_allocation_binding(revision)
    elif args.resource == "blueprint" and args.command == "get":
        by_name = LOWERCASE_UUID.fullmatch(args.identifier) is None
        if by_name:
            require_revision(revision, BLUEPRINT_NAME_REVISION, "blueprint get-by-name")
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / DATABASE_NAME, timeout=30)) as database:
        if args.resource in ("unit", "ledger"):
            return run_unit(database, args, fields)
        if args.resource == "module":
            return run_module(database, args, fields)
        if args.resource == "tag":
            return run_tag(database, args, fields)

        ensure_blueprints_table(database)

        if args.resource == "allocation":
            return run_allocation(database, args, fields, revision)
        if args.command == "create":
            return create_blueprint(database, fields)
        if args.command == "list":
            rows = database.execute("SELECT body FROM blueprints")
            return sorted(
                (json.loads(body) for (body,) in rows),
                key=lambda item: (item["created_at"], item["name"], item["uuid"]),
            )
        if args.command == "get":
            return get_blueprint(database, args.identifier, by_name)
        if args.uuid is not None and not args.uuid.isascii():
            raise identifier_not_found(args.uuid)
        if args.names is not None:
            return delete_by_names(database, args.names)

        with database:
            deletion = database.execute("DELETE FROM blueprints WHERE uuid = ?", (args.uuid,))
            if deletion.rowcount == 0:
                raise identifier_not_found(args.uuid)
        return {"deleted": 1}


def main():
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)

    try:
        configured_rules_file, argv = load_startup_configuration(sys.argv[1:])
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": str(error)}))
        return 1

    revision = MIN_REVISION
    try:
        revision, argv = negotiate_revision(argv)
        args = parse_args(argv, configured_rules_file)
        if args.resource == "version":
            print(json.dumps({
                "max_revision": format_revision(MAX_REVISION),
                "min_revision": format_revision(MIN_REVISION),
            }))
            return 0

        result = run(args, revision)
        if isinstance(result, list):
            key = "capabilities" if args.resource == "ledger" else f"{args.resource}s"
            result = {key: result}
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": str(error), "revision": format_revision(revision)}))
        return 1
    except (OSError, sqlite3.Error, UnicodeError) as error:
        print(json.dumps({"error": "validation_error", "detail": str(error), "revision": format_revision(revision)}))
        return 1

    print(json.dumps({**result, "revision": format_revision(revision)}))
    return int(args.resource == "check" and result["status"] == "fail")


if __name__ == "__main__":
    sys.exit(main())
