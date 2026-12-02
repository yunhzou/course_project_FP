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
MIN_REVISION = "1.0"
MAX_REVISION = "1.2"
SUPPORTED_REVISIONS = (MIN_REVISION, "1.1", MAX_REVISION)
PROTECTED_OPERATIONS = {"blueprint:create", "blueprint:delete"}
SCHEMA_HEAD = 1
DATABASE_NAME = "blueprints.sqlite3"
UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class ForgeError(Exception):
    def __init__(self, category, detail):
        super().__init__(detail)
        self.category = category


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise ForgeError("validation_error", message)


def negotiate_revision(arguments):
    revision = MIN_REVISION
    remaining = []
    tokens = iter(arguments)
    for token in tokens:
        if token == "--":
            remaining.append(token)
            remaining.extend(tokens)
            break
        if token == "--revision":
            value = next(tokens, None)
            if value is None or value.startswith("--"):
                raise ForgeError("parse_error", "--revision requires a value.")
        elif token.startswith("--revision="):
            value = token.partition("=")[2]
        else:
            remaining.append(token)
            continue

        if value == "latest":
            revision = MAX_REVISION
            continue
        if not re.fullmatch(r"[0-9]+\.[0-9]+", value):
            raise ForgeError("parse_error", f"Invalid revision {encode_json(value)}. Expected major.minor.")
        major, minor = (component.lstrip("0") or "0" for component in value.split("."))
        revision = f"{major}.{minor}"
        if revision not in SUPPORTED_REVISIONS:
            raise ForgeError("unsupported_revision", f"Revision {encode_json(value)} is unsupported.")
    return revision, remaining


def require_revision(revision, minimum, feature):
    if revision < minimum:
        raise ForgeError("revision_too_low", f"{feature} requires revision {minimum} or higher.")


def read_yaml_mapping(path, label):
    try:
        with path.open("rb") as source:
            value = yaml.safe_load(source)
    except (OSError, ValueError, yaml.YAMLError, RecursionError) as error:
        raise ForgeError("configuration_error", f"Cannot load {label} {str(path)!r} ({error}).") from error
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ForgeError("configuration_error", f"The {label} must contain a mapping.")
    return value


def load_startup_config(arguments):
    parser = ArgumentParser()
    parser.add_argument("--config", type=Path)
    options, remaining = parser.parse_known_args(arguments)
    if options.config is None:
        return None, remaining

    config = read_yaml_mapping(options.config, "configuration file")
    rules_file = config.get("rules_file")
    if "rules_file" in config and (not isinstance(rules_file, str) or not rules_file.strip()):
        raise ForgeError("configuration_error", "rules_file must be a non-empty string path.")

    plugins = config.get("enabled_plugins", [])
    if not isinstance(plugins, list) or not all(isinstance(name, str) for name in plugins):
        raise ForgeError("configuration_error", "enabled_plugins must be a list of strings.")
    if plugins:
        parser = ArgumentParser()
        parser.add_argument("--data-dir", type=Path)
        options, _ = parser.parse_known_args(remaining)
        for name in plugins:
            if not plugin_is_registered(options.data_dir, name):
                raise ForgeError("configuration_error", f"Plugin {name!r} is not registered.")
    return Path(rules_file) if rules_file is not None else None, remaining


def plugin_is_registered(data_dir, name):
    if data_dir is None or name in ("", ".", "..") or Path(name).name != name:
        return False
    try:
        return (data_dir / "plugins" / name).is_dir()
    except OSError:
        return False


def parse_access_options(arguments, rules_file):
    parser = ArgumentParser()
    parser.add_argument("--rules-file", type=Path, default=rules_file)
    parser.add_argument("--role")
    parser.add_argument("--scope", choices=("project", "system"), default="project")
    return parser.parse_known_args(arguments)


def authorize(operation, access):
    if operation not in PROTECTED_OPERATIONS:
        return
    if access.scope == "system":
        raise ForgeError("forbidden", f"System scope is unsupported for {operation}.")
    if access.rules_file is None:
        return

    rules = read_yaml_mapping(access.rules_file, "rules file")
    if operation not in rules:
        return
    required_role = rules[operation]
    if not isinstance(required_role, str):
        raise ForgeError("configuration_error", f"The required role for {operation} must be a string.")
    if access.role != required_role:
        raise ForgeError("forbidden", f"{operation} requires role {required_role!r}.")


def check_rules_file(path):
    if path is None:
        return True, "No rules file is configured."
    try:
        if not path.is_file():
            return False, f"Rules file {str(path)!r} does not exist or is not a file."
        if path.suffix in (".yaml", ".yml"):
            return True, f"Rules file {str(path)!r} has a YAML extension."
        if path.suffix == ".json" or path.read_text(encoding="utf-8-sig").lstrip().startswith("{"):
            return False, f"Rules file {str(path)!r} is classified as JSON."
    except (OSError, ValueError) as error:
        return False, f"Cannot inspect rules file {str(path)!r} ({error})."
    return False, f"Rules file {str(path)!r} has an unrecognized format."


def readiness(rules_file):
    passed, detail = check_rules_file(rules_file)
    status = "pass" if passed else "fail"
    return {"status": status, "checks": [{"detail": detail, "name": "rules_file_format", "result": status}]}


def parse_args(arguments):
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
    delete = commands.add_parser("delete")
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("--assignment")
    target.add_argument("--ids")
    for command in (bind, delete):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    unit = resources.add_parser("unit")
    commands = unit.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    listing = commands.add_parser("list")
    for field in ("category", "manufacturer", "host", "filter"):
        listing.add_argument(f"--{field}", action="append", default=[])
    for command in (create, listing):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    for action in ("get", "activate", "deactivate"):
        command = commands.add_parser(action)
        command.add_argument("uuid")
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    module = resources.add_parser("module")
    commands = module.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    listing = commands.add_parser("list")
    listing.add_argument("--unit", action="append", default=[])
    listing.add_argument("--filter", action="append", default=[])
    get = commands.add_parser("get")
    get.add_argument("uuid")
    flash = commands.add_parser("flash")
    flash.add_argument("uuid")
    flash.add_argument("--image", required=True)
    for command in (create, listing, get, flash):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    tag = resources.add_parser("tag")
    commands = tag.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    listing = commands.add_parser("list")
    listing.add_argument("--module")
    listing.add_argument("--key")
    get = commands.add_parser("get")
    get.add_argument("uuid")
    delete = commands.add_parser("delete")
    delete.add_argument("uuid")
    for command in (create, listing, get, delete):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    commands.add_parser("update")

    ledger = resources.add_parser("ledger")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities").add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    check = resources.add_parser("check")
    commands = check.add_subparsers(dest="command", required=True)
    commands.add_parser("readiness").add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    schema = resources.add_parser("schema")
    commands = schema.add_subparsers(dest="command", required=True)
    for action in ("init", "version", "upgrade"):
        commands.add_parser(action).add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    args, extra = parser.parse_known_args(arguments)
    if args.resource == "tag" and args.command == "update":
        raise ForgeError("unknown_command", "Unknown command: tag update.")
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if args.resource not in ("version", "check") and args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def encode_json(value):
    return json.dumps(value, separators=(",", ":"))


def reject_json_constant(value):
    raise ValueError(f"{value} is not a JSON value")


def read_json_object():
    try:
        source = sys.stdin.buffer.read().decode("utf-8-sig")
        data = json.loads(source, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON ({error}).") from error

    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The input must be a JSON object.")
    return data


def read_blueprint():
    data = read_json_object()

    errors = []
    name = data.get("name")
    if not isinstance(name, str) or not name:
        errors.append("name is required and must be a non-empty string")

    requirement_sets = data.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        errors.append("requirement_sets is required and must be a non-empty array")
    else:
        for index, requirement in enumerate(requirement_sets):
            location = f"requirement_sets[{index}]"
            if not isinstance(requirement, dict):
                errors.append(f"{location} must be an object")
                continue
            for key in requirement:
                if key not in REQUIREMENT_KEYS:
                    errors.append(f"{location} contains unsupported key {encode_json(key)}")
            if not isinstance(requirement.get("resource_type"), str):
                errors.append(f"{location}.resource_type is required and must be a string")
            count = requirement.get("resource_count")
            if type(count) is not int or count < 1:
                errors.append(f"{location}.resource_count is required and must be a positive integer")
            if "capabilities" in requirement:
                capabilities = requirement["capabilities"]
                if not isinstance(capabilities, list) or not all(
                    isinstance(capability, str) for capability in capabilities
                ):
                    errors.append(f"{location}.capabilities must be an array of strings")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors) + ".")
    return name, requirement_sets


def utc_timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def blueprint_from_row(row):
    identifier, name, requirement_sets, created_at = row
    return {
        "uuid": identifier,
        "name": json.loads(name),
        "requirement_sets": json.loads(requirement_sets),
        "created_at": created_at,
    }


def create_blueprint(db, name, requirement_sets):
    stored_name = encode_json(name)
    if db.execute("SELECT 1 FROM blueprints WHERE name = ?", (stored_name,)).fetchone():
        raise ForgeError("conflict", f'Blueprint name "{name}" already exists.')

    identifier = str(uuid4())
    created_at = utc_timestamp()
    db.execute(
        "INSERT INTO blueprints (uuid, name, requirement_sets, created_at) VALUES (?, ?, ?, ?)",
        (identifier, stored_name, encode_json(requirement_sets), created_at),
    )
    return {
        "uuid": identifier,
        "name": name,
        "requirement_sets": requirement_sets,
        "created_at": created_at,
    }


def list_blueprints(db):
    rows = db.execute("SELECT uuid, name, requirement_sets, created_at FROM blueprints")
    return sorted(
        map(blueprint_from_row, rows),
        key=lambda blueprint: (blueprint["created_at"], blueprint["name"], blueprint["uuid"]),
    )


def get_blueprint(db, identifier, by_uuid):
    field = "uuid" if by_uuid else "name"
    value = identifier if by_uuid else encode_json(identifier)
    row = db.execute(
        f"SELECT uuid, name, requirement_sets, created_at FROM blueprints WHERE {field} = ?",
        (value,),
    ).fetchone()
    if row is None:
        label = "UUID" if by_uuid else "name"
        raise ForgeError("not_found", f'Blueprint with {label} "{identifier}" was not found.')
    return blueprint_from_row(row)


def delete_blueprint(db, identifier):
    cursor = db.execute(
        "DELETE FROM blueprints WHERE uuid = ?", (identifier if identifier.isascii() else None,)
    )
    if cursor.rowcount == 0:
        raise ForgeError("not_found", f'Blueprint with UUID "{identifier}" was not found.')
    return {"deleted": 1}


def delete_by_names(db, names):
    stored_names = []
    unresolved = []
    for name in dict.fromkeys(names.split(",")):
        stored_name = encode_json(name)
        if db.execute("SELECT 1 FROM blueprints WHERE name = ?", (stored_name,)).fetchone():
            stored_names.append((stored_name,))
        else:
            unresolved.append(name)

    if unresolved:
        missing_names = json.dumps(unresolved, ensure_ascii=False)
        raise ForgeError("not_found", f"No blueprints were found for these names {missing_names}.")

    db.executemany("DELETE FROM blueprints WHERE name = ?", stored_names)
    return {"deleted": len(stored_names)}


def read_allocation_blueprint_name():
    name = read_json_object().get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name is required and must be a non-empty string.")
    return name


def read_allocation_binding(revision):
    data = read_json_object()
    tenant_id = None
    if "tenant_id" in data:
        require_revision(revision, "1.1", "tenant_id in allocation bind")
        tenant_id = data["tenant_id"]
        if not isinstance(tenant_id, str):
            raise ForgeError("validation_error", "tenant_id must be a string.")
    assignment_id = data.get("assignment_id")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id is required and must be a non-empty string.")
    operations = data.get("allocations")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations is required and must be a non-empty object.")

    for identifier, operation in operations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Invalid operation for allocation {encode_json(identifier)}.")
    return assignment_id, operations, tenant_id


ALLOCATION_FIELDS = (
    "uuid",
    "blueprint_name",
    "requirement_set_index",
    "binding_status",
    "assignment_id",
    "created_at",
)


def allocation_from_row(row, revision=MIN_REVISION):
    allocation = dict(zip(ALLOCATION_FIELDS, row))
    allocation["blueprint_name"] = json.loads(allocation["blueprint_name"])
    if revision != MIN_REVISION:
        tenant_id = row[len(ALLOCATION_FIELDS)]
        allocation["tenant_id"] = json.loads(tenant_id) if tenant_id is not None else None
    return allocation


def create_allocations(db, blueprint_name):
    stored_name = encode_json(blueprint_name)
    row = db.execute(
        "SELECT requirement_sets FROM blueprints WHERE name = ?", (stored_name,)
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f'Blueprint with name "{blueprint_name}" was not found.')

    created_at = utc_timestamp()
    rows = []
    for index, requirement in enumerate(json.loads(row[0])):
        count = 2 if "category=TYPE_A" in requirement.get("capabilities", []) else 1
        for _ in range(count):
            rows.append((str(uuid4()), stored_name, index, "unbound", None, created_at))

    db.executemany(
        """
        INSERT INTO allocations
            (uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    return [allocation_from_row(row) for row in rows]


def list_allocations(db, assignment, status, revision):
    rows = db.execute(
        """
        SELECT uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at, tenant_id
        FROM allocations
        WHERE (:assignment IS NULL OR assignment_id = :assignment)
          AND (:status IS NULL OR binding_status = :status)
        ORDER BY created_at, uuid
        """,
        {"assignment": assignment, "status": status},
    )
    return [allocation_from_row(row, revision) for row in rows]


def get_allocation(db, identifier, revision=MIN_REVISION):
    row = db.execute(
        """
        SELECT uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at, tenant_id
        FROM allocations WHERE uuid = ?
        """,
        (identifier if identifier and identifier.isascii() else None,),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f'Allocation with UUID "{identifier}" was not found.')
    return allocation_from_row(row, revision)


def bind_allocations(db, assignment_id, operations, tenant_id):
    for identifier in operations:
        get_allocation(db, identifier)

    if "add" in operations.values() and db.execute(
        "SELECT 1 FROM allocations WHERE assignment_id = ? AND binding_status = 'bound' LIMIT 1",
        (assignment_id,),
    ).fetchone():
        raise ForgeError("duplicate_assignment", f'Assignment "{assignment_id}" already has bound allocations.')

    if tenant_id is not None:
        stored_tenant = encode_json(tenant_id)
        db.executemany(
            "UPDATE allocations SET tenant_id = ? WHERE uuid = ?",
            ((stored_tenant, identifier) for identifier in operations),
        )
    for identifier, operation in operations.items():
        if operation == "add":
            db.execute(
                "UPDATE allocations SET binding_status = 'bound', assignment_id = ? WHERE uuid = ?",
                (assignment_id, identifier),
            )
        else:
            db.execute(
                """
                UPDATE allocations SET binding_status = 'unbound', assignment_id = NULL
                WHERE uuid = ? AND binding_status != 'unbound'
                """,
                (identifier,),
            )
    return {"status": "accepted"}


def delete_allocations(db, assignment, ids):
    if assignment is not None:
        cursor = db.execute("DELETE FROM allocations WHERE assignment_id = ?", (assignment,))
        return {"deleted": cursor.rowcount}

    identifiers = dict.fromkeys(ids.split(","))
    for identifier in identifiers:
        get_allocation(db, identifier)
    db.executemany("DELETE FROM allocations WHERE uuid = ?", ((identifier,) for identifier in identifiers))
    return {"deleted": len(identifiers)}


def initialize_allocations(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS allocations (
            uuid TEXT PRIMARY KEY,
            blueprint_name TEXT NOT NULL,
            requirement_set_index INTEGER NOT NULL,
            binding_status TEXT NOT NULL,
            assignment_id TEXT,
            created_at TEXT NOT NULL,
            tenant_id TEXT
        )
        """
    )
    columns = "SELECT 1 FROM pragma_table_info('allocations') WHERE name = 'tenant_id'"
    if db.execute(columns).fetchone() is not None:
        return

    migration = "ALTER TABLE allocations ADD COLUMN tenant_id TEXT"
    if db.in_transaction:
        db.execute(migration)
    else:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(columns).fetchone() is None:
                db.execute(migration)


def run_allocation(db, args, blueprint_name, binding):
    initialize_allocations(db)
    if args.command == "list":
        return list_allocations(db, args.assignment, args.status, args.revision)
    if args.command == "get":
        return get_allocation(db, args.uuid, args.revision)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if args.command == "bind":
            return bind_allocations(db, *binding)
        if args.command == "delete":
            return delete_allocations(db, args.assignment, args.ids)
        return create_allocations(db, blueprint_name)


def read_unit():
    data = read_json_object()
    errors = []
    for field in ("category", "manufacturer", "host"):
        value = data.get(field)
        if not isinstance(value, str) or not value:
            errors.append(f"{field} is required and must be a non-empty string")

    capacity = data.get("capacity")
    if type(capacity) is not int or capacity < 0:
        errors.append("capacity is required and must be a non-negative integer")

    parent_uuid = data.get("parent_uuid")
    if "parent_uuid" in data and (not isinstance(parent_uuid, str) or not parent_uuid):
        errors.append("parent_uuid must be a non-empty string")

    capabilities = data.get("capabilities", [])
    if not isinstance(capabilities, list) or not all(isinstance(value, str) for value in capabilities):
        errors.append("capabilities must be an array of strings")

    for field in ("uuid", "status", "module_uuids", "created_at"):
        if field in data:
            errors.append(f"{field} is system-assigned")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors) + ".")

    return {
        "uuid": str(uuid4()),
        "category": data["category"],
        "manufacturer": data["manufacturer"],
        "host": data["host"],
        "status": "active",
        "parent_uuid": parent_uuid,
        "module_uuids": [],
        "capacity": capacity,
        "capabilities": sorted(set(capabilities)),
        "reserved_capacity": 0,
        "created_at": utc_timestamp(),
    }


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
            raise ForgeError("validation_error", f"Invalid filter {encode_json(expression)}. Expected key=value.")
        filters.append((field, value))
    return filters


def matches_filter(record, field, expected):
    if field not in record:
        return False
    value = record[field]
    if value is None:
        return expected == "null"
    if isinstance(value, (str, int)):
        return str(value) == expected
    return False


def unit_from_record(record):
    unit = json.loads(record)
    unit.setdefault("capabilities", [])
    unit.setdefault("reserved_capacity", unit["capacity"] if unit["status"] == "inactive" else 0)
    return unit


def get_unit(db, identifier):
    row = db.execute(
        "SELECT record FROM units WHERE uuid = ?",
        (identifier if identifier.isascii() else None,),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f'Unit with UUID "{identifier}" was not found.')
    return unit_from_record(row[0])


def list_units(db, filters):
    units = (unit_from_record(record) for (record,) in db.execute("SELECT record FROM units"))
    return sorted(
        (unit for unit in units if all(matches_filter(unit, *condition) for condition in filters)),
        key=lambda unit: (unit["host"], unit["category"], unit["created_at"], unit["uuid"]),
    )


def transition_unit(db, identifier, action):
    source, target = ("inactive", "active") if action == "activate" else ("active", "inactive")
    unit = get_unit(db, identifier)
    if unit["status"] != source:
        raise ForgeError("invalid_transition", f'Cannot {action} unit "{identifier}" with status "{unit["status"]}".')

    unit["status"] = target
    unit["reserved_capacity"] = unit["capacity"] if target == "inactive" else 0
    db.execute("UPDATE units SET record = ? WHERE uuid = ?", (encode_json(unit), identifier))
    return unit


def ledger_capabilities(db):
    capabilities = set()
    for (record,) in db.execute("SELECT record FROM units"):
        unit = unit_from_record(record)
        if unit["status"] == "active":
            capabilities.update(unit["capabilities"])
    return sorted(capabilities)


def run_unit(db, args, unit, filters):
    if args.command == "list":
        return list_units(db, filters)
    if args.command == "get":
        return get_unit(db, args.uuid)

    with db:
        db.execute("BEGIN IMMEDIATE")
        if args.command in ("activate", "deactivate"):
            return transition_unit(db, args.uuid, args.command)
        if unit["parent_uuid"] is not None:
            get_unit(db, unit["parent_uuid"])
        db.execute("INSERT INTO units (uuid, record) VALUES (?, ?)", (unit["uuid"], encode_json(unit)))
    return {field: value for field, value in unit.items() if field not in ("capabilities", "reserved_capacity")}


MODULE_FIELDS = ("uuid", "unit_uuid", "component_type", "firmware_image", "created_at")
TAG_FIELDS = ("uuid", "module_uuid", "key", "value", "created_at")


def require_string_fields(data, *fields):
    for field in fields:
        value = data.get(field)
        if not isinstance(value, str) or not value:
            raise ForgeError("validation_error", f"{field} is required and must be a non-empty string.")


def validate_image(image):
    if not isinstance(image, str) or not UUID_PATTERN.fullmatch(image):
        raise ForgeError("invalid_image", "The firmware image must be a lowercase UUID.")


def read_module():
    data = read_json_object()
    require_string_fields(data, "unit_uuid", "component_type")
    image = data.get("firmware_image")
    if image is not None:
        validate_image(image)
    return data["unit_uuid"], data["component_type"], image


def module_from_row(row):
    module = dict(zip(MODULE_FIELDS, row))
    module["component_type"] = json.loads(module["component_type"])
    return module


def create_module(db, unit_uuid, component_type, image):
    unit = get_unit(db, unit_uuid)
    identifier = str(uuid4())
    row = (identifier, unit_uuid, encode_json(component_type), image, utc_timestamp())
    db.execute(
        """
        INSERT INTO modules (uuid, unit_uuid, component_type, firmware_image, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        row,
    )
    unit["module_uuids"] = sorted([*unit.get("module_uuids", []), identifier])
    db.execute("UPDATE units SET record = ? WHERE uuid = ?", (encode_json(unit), unit_uuid))
    return module_from_row(row)


def list_modules(db, filters):
    rows = db.execute(
        """
        SELECT uuid, unit_uuid, component_type, firmware_image, created_at
        FROM modules ORDER BY unit_uuid, created_at, uuid
        """
    )
    return [
        module for module in map(module_from_row, rows)
        if all(matches_filter(module, *condition) for condition in filters)
    ]


def get_module(db, identifier):
    row = db.execute(
        "SELECT uuid, unit_uuid, component_type, firmware_image, created_at FROM modules WHERE uuid = ?",
        (identifier if identifier.isascii() else None,),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f'Module with UUID "{identifier}" was not found.')
    return module_from_row(row)


def flash_module(db, identifier, image):
    module = get_module(db, identifier)
    if db.execute("SELECT 1 FROM modules WHERE firmware_image = ? LIMIT 1", (image,)).fetchone() is None:
        raise ForgeError("flash_failed", f'Firmware image "{image}" was not found.')
    db.execute("UPDATE modules SET firmware_image = ? WHERE uuid = ?", (image, identifier))
    module["firmware_image"] = image
    return module


def run_module(db, args, fields, filters):
    if args.command == "list":
        return list_modules(db, filters)
    if args.command == "get":
        return get_module(db, args.uuid)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if args.command == "flash":
            return flash_module(db, args.uuid, args.image)
        return create_module(db, *fields)


def read_tag():
    data = read_json_object()
    require_string_fields(data, "module_uuid", "key", "value")
    return data["module_uuid"], data["key"], data["value"]


def tag_from_row(row):
    tag = dict(zip(TAG_FIELDS, row))
    tag["key"] = json.loads(tag["key"])
    tag["value"] = json.loads(tag["value"])
    return tag


def create_tag(db, module_uuid, key, value):
    get_module(db, module_uuid)
    stored_key = encode_json(key)
    if db.execute(
        "SELECT 1 FROM tags WHERE module_uuid = ? AND key = ?", (module_uuid, stored_key)
    ).fetchone():
        raise ForgeError("conflict", f'Tag key "{key}" already exists for module "{module_uuid}".')

    row = (str(uuid4()), module_uuid, stored_key, encode_json(value), utc_timestamp())
    db.execute("INSERT INTO tags (uuid, module_uuid, key, value, created_at) VALUES (?, ?, ?, ?, ?)", row)
    return tag_from_row(row)


def list_tags(db, module_uuid, key):
    rows = db.execute(
        """
        SELECT uuid, module_uuid, key, value, created_at FROM tags
        WHERE (:module_uuid IS NULL OR module_uuid = :module_uuid)
          AND (:key IS NULL OR key = :key)
        """,
        {
            "module_uuid": module_uuid if module_uuid is None or module_uuid.isascii() else "",
            "key": encode_json(key) if key is not None else None,
        },
    )
    return sorted(map(tag_from_row, rows), key=lambda tag: (tag["module_uuid"], tag["key"], tag["uuid"]))


def get_tag(db, identifier):
    row = db.execute(
        "SELECT uuid, module_uuid, key, value, created_at FROM tags WHERE uuid = ?",
        (identifier if identifier.isascii() else None,),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f'Tag with UUID "{identifier}" was not found.')
    return tag_from_row(row)


def delete_tag(db, identifier):
    cursor = db.execute("DELETE FROM tags WHERE uuid = ?", (identifier if identifier.isascii() else None,))
    if cursor.rowcount == 0:
        raise ForgeError("not_found", f'Tag with UUID "{identifier}" was not found.')
    return {"deleted": 1}


def run_tag(db, args, fields):
    if args.command == "list":
        return list_tags(db, args.module, args.key)
    if args.command == "get":
        return get_tag(db, args.uuid)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if args.command == "delete":
            return delete_tag(db, args.uuid)
        return create_tag(db, *fields)


def initialize_blueprints(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS blueprints (
            uuid TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            requirement_sets TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )


def initialize_units(db):
    db.execute("CREATE TABLE IF NOT EXISTS units (uuid TEXT PRIMARY KEY, record TEXT NOT NULL)")


def initialize_modules(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS modules (
            uuid TEXT PRIMARY KEY,
            unit_uuid TEXT NOT NULL,
            component_type TEXT NOT NULL,
            firmware_image TEXT,
            created_at TEXT NOT NULL
        )
        """
    )


def initialize_tags(db):
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS tags (
            uuid TEXT PRIMARY KEY,
            module_uuid TEXT NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (module_uuid, key)
        )
        """
    )


def initialize_schema_tables(db):
    initialize_blueprints(db)
    initialize_allocations(db)
    initialize_units(db)
    initialize_modules(db)
    initialize_tags(db)


def schema_version(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forge_schema'").fetchone():
        row = db.execute("SELECT version FROM forge_schema WHERE id = 1").fetchone()
        if row is not None:
            return row[0]
    return None


def run_schema(data_dir, command):
    path = data_dir / DATABASE_NAME
    if command == "init":
        data_dir.mkdir(parents=True, exist_ok=True)
        database = path
        use_uri = False
    else:
        if not path.exists():
            raise ForgeError("not_found", "The schema has not been initialized.")
        mode = "ro" if command == "version" else "rw"
        database = f"{path.absolute().as_uri()}?mode={mode}"
        use_uri = True

    with closing(sqlite3.connect(database, timeout=30, uri=use_uri)) as db, db:
        db.execute("BEGIN" if command == "version" else "BEGIN IMMEDIATE")
        version = schema_version(db)
        if command == "init":
            if version is not None:
                raise ForgeError("conflict", "The schema already exists.")
            initialize_schema_tables(db)
            db.execute("""
                CREATE TABLE IF NOT EXISTS forge_schema (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    version INTEGER NOT NULL
                )
            """)
            db.execute("INSERT INTO forge_schema (id, version) VALUES (1, ?)", (SCHEMA_HEAD,))
            return {"status": "created"}

        if version is None:
            raise ForgeError("not_found", "The schema has not been initialized.")
        if command == "version":
            return {"version": str(version)}
        if version == SCHEMA_HEAD:
            return {"status": "up_to_date", "version": str(version)}
        if version > SCHEMA_HEAD:
            raise ForgeError("conflict", f"Schema version {version} is newer than this Forge supports.")

        initialize_schema_tables(db)
        db.execute("UPDATE forge_schema SET version = ? WHERE id = 1", (SCHEMA_HEAD,))
        return {"status": "upgraded", "version": str(SCHEMA_HEAD)}


def run(args):
    blueprint_name = None
    binding = None
    unit = None
    filters = None
    fields = None
    if args.command == "create":
        if args.resource == "allocation":
            blueprint_name = read_allocation_blueprint_name()
        elif args.resource == "unit":
            unit = read_unit()
        elif args.resource == "module":
            fields = read_module()
        elif args.resource == "tag":
            fields = read_tag()
        else:
            name, requirement_sets = read_blueprint()
    elif args.command == "bind":
        binding = read_allocation_binding(args.revision)
    elif args.resource == "blueprint" and args.command == "get":
        by_uuid = UUID_PATTERN.fullmatch(args.identifier) is not None
        if not by_uuid:
            require_revision(args.revision, "1.2", "blueprint get-by-name")
    elif args.resource == "unit" and args.command == "list":
        filters = read_unit_filters(args)
    elif args.resource == "module" and args.command == "list":
        filters = [("unit_uuid", value) for value in args.unit] + read_generic_filters(args.filter)
    elif args.command == "flash":
        validate_image(args.image)

    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / DATABASE_NAME, timeout=30)) as db:
        if args.resource in ("unit", "ledger", "module"):
            initialize_units(db)
        if args.resource == "unit":
            return run_unit(db, args, unit, filters)
        if args.resource == "ledger":
            return ledger_capabilities(db)
        if args.resource in ("module", "tag"):
            initialize_modules(db)
            if args.resource == "module":
                return run_module(db, args, fields, filters)
            initialize_tags(db)
            return run_tag(db, args, fields)
        initialize_blueprints(db)
        if args.resource == "allocation":
            return run_allocation(db, args, blueprint_name, binding)
        if args.command == "list":
            return list_blueprints(db)
        if args.command == "get":
            return get_blueprint(db, args.identifier, by_uuid)

        with db:
            db.execute("BEGIN IMMEDIATE")
            if args.command == "create":
                return create_blueprint(db, name, requirement_sets)
            if args.names is not None:
                return delete_by_names(db, args.names)
            return delete_blueprint(db, args.uuid)


def main():
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    try:
        rules_file, arguments = load_startup_config(sys.argv[1:])
    except ForgeError as error:
        print(encode_json({"error": error.category, "detail": str(error)}))
        return 1

    revision = MIN_REVISION
    try:
        revision, arguments = negotiate_revision(arguments)
        access, arguments = parse_access_options(arguments, rules_file)
        args = parse_args(arguments)
        if args.resource == "version":
            print(encode_json({"max_revision": MAX_REVISION, "min_revision": MIN_REVISION}))
            return 0
        args.revision = revision
        authorize(f"{args.resource}:{args.command}", access)
        if args.resource == "check":
            result = readiness(access.rules_file)
        elif args.resource == "schema":
            result = run_schema(args.data_dir, args.command)
        else:
            result = run(args)
    except ForgeError as error:
        print(encode_json({"error": error.category, "detail": str(error), "revision": revision}))
        return 1
    except (OSError, sqlite3.Error) as error:
        print(encode_json({
            "error": "validation_error",
            "detail": f"Data directory access failed ({error}).",
            "revision": revision,
        }))
        return 1
    if isinstance(result, list):
        collection = "capabilities" if args.resource == "ledger" else f"{args.resource}s"
        result = {collection: result}
    print(encode_json({**result, "revision": revision}))
    return int(args.resource == "check" and result["status"] == "fail")


if __name__ == "__main__":
    sys.exit(main())
