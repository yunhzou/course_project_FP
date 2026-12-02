import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys
from uuid import uuid4

import yaml


MIN_REVISION = (1, 0)
MAX_REVISION = (1, 2)
SCHEMA_HEAD = 1
PROTECTED_OPERATIONS = {"blueprint:create", "blueprint:delete"}
UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class ForgeError(Exception):
    def __init__(self, category, detail):
        super().__init__(detail)
        self.category = category
        self.detail = detail


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs, add_help=False, allow_abbrev=False)

    def error(self, message):
        raise ForgeError("validation_error", message)


def format_revision(revision):
    return f"{revision[0]}.{revision[1]}"


def negotiate_revision(arguments):
    revision = MIN_REVISION
    remaining = []
    tokens = iter(arguments)
    for token in tokens:
        if token == "--":
            remaining.extend((token, *tokens))
            break
        option, separator, value = token.partition("=")
        if option != "--revision":
            remaining.append(token)
            continue
        if not separator:
            value = next(tokens, None)
            if value is None or value.startswith("--"):
                raise ForgeError("parse_error", "--revision requires a value.")
        if value == "latest":
            revision = MAX_REVISION
            continue
        match = re.fullmatch(r"([0-9]+)\.([0-9]+)", value)
        if match is None:
            raise ForgeError("parse_error", f"Invalid revision {value!r}. Expected major.minor.")
        revision = tuple(map(int, match.groups()))
        if not MIN_REVISION <= revision <= MAX_REVISION:
            raise ForgeError("unsupported_revision", f"Revision {value!r} is not supported.")
    return revision, remaining


def require_revision(revision, minimum, feature):
    if revision < minimum:
        raise ForgeError("revision_too_low", f"{feature} requires revision {format_revision(minimum)}.")


def read_yaml_mapping(path, label):
    try:
        with path.open(encoding="utf-8") as stream:
            data = yaml.safe_load(stream)
    except (OSError, ValueError, yaml.YAMLError, RecursionError) as error:
        raise ForgeError("configuration_error", f"Could not read {label} {str(path)!r}: {error}") from error
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ForgeError("configuration_error", f"The {label} must contain a mapping.")
    return data


def load_startup_options(arguments):
    parser = ArgumentParser()
    parser.add_argument("--config", type=Path)
    parser.add_argument("--rules-file", type=Path)
    parser.add_argument("--role")
    parser.add_argument("--scope", default="project")
    options, remaining = parser.parse_known_args(arguments)

    if options.config is None:
        return options, remaining

    config = read_yaml_mapping(options.config, "configuration file")
    if "rules_file" in config:
        path = config["rules_file"]
        if not isinstance(path, str) or not path:
            raise ForgeError("configuration_error", "rules_file must be a non-empty string path.")
        if options.rules_file is None:
            options.rules_file = Path(path)

    plugins = config.get("enabled_plugins", [])
    if not isinstance(plugins, list) or any(not isinstance(name, str) for name in plugins):
        raise ForgeError("configuration_error", "enabled_plugins must be a list of strings.")
    if plugins:
        data_dir_parser = ArgumentParser()
        data_dir_parser.add_argument("--data-dir", type=Path)
        data_options, _ = data_dir_parser.parse_known_args(remaining)
        for name in plugins:
            try:
                registered = (
                    data_options.data_dir is not None
                    and Path(name).name == name
                    and name not in {"", ".", ".."}
                    and (data_options.data_dir / "plugins" / name).is_dir()
                )
            except OSError as error:
                raise ForgeError("configuration_error", f"Could not check plugin {name!r}: {error}") from error
            if not registered:
                raise ForgeError("configuration_error", f"Plugin {name!r} is not registered.")
    return options, remaining


def authorize_blueprint(operation, options):
    if options.scope == "system":
        raise ForgeError("forbidden", f"{operation} does not support system scope.")
    if options.rules_file is None:
        return

    rules = read_yaml_mapping(options.rules_file, "rules file")
    if operation not in rules:
        return
    required_role = rules[operation]
    if not isinstance(required_role, str):
        raise ForgeError("configuration_error", f"The required role for {operation} must be a string.")
    if options.role != required_role:
        raise ForgeError("forbidden", f"{operation} requires role {required_role!r}.")


def check_rules_file_format(path):
    if path is None:
        return True, "No rules file is configured."
    try:
        if not path.is_file():
            return False, f"Rules file {str(path)!r} does not exist or is not a file."
        extension = path.suffix
        if extension in {".yaml", ".yml"}:
            return True, "The rules file has a YAML extension."
        if extension == ".json":
            return False, "The rules file has a JSON extension. A YAML file is required."
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                content = line.lstrip()
                if content:
                    if content.startswith("{"):
                        return False, "The rules file appears to be JSON. A YAML file is required."
                    break
    except (OSError, ValueError) as error:
        return False, f"Could not inspect the rules file: {error}"
    return False, "The rules file has an unrecognized extension. A YAML extension is required."


def check_readiness(rules_file):
    passed, detail = check_rules_file_format(rules_file)
    result = "pass" if passed else "fail"
    return {
        "status": result,
        "checks": [{"detail": detail, "name": "rules_file_format", "result": result}],
    }


def parse_arguments(arguments):
    parser = ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    resources = parser.add_subparsers(dest="resource", required=True)
    resources.add_parser("version")

    check = resources.add_parser("check")
    commands = check.add_subparsers(dest="command", required=True)
    commands.add_parser("readiness").add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

    schema = resources.add_parser("schema")
    commands = schema.add_subparsers(dest="command", required=True)
    for command in ("init", "version", "upgrade"):
        commands.add_parser(command).add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)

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
    listing.add_argument("--category", action="append", default=[])
    listing.add_argument("--manufacturer", action="append", default=[])
    listing.add_argument("--host", action="append", default=[])
    listing.add_argument("--filter", action="append", default=[])
    commands.add_parser("get").add_argument("uuid")
    commands.add_parser("activate").add_argument("uuid")
    commands.add_parser("deactivate").add_argument("uuid")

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
    commands.add_parser("get").add_argument("uuid")
    commands.add_parser("delete").add_argument("uuid")
    commands.add_parser("update")

    ledger = resources.add_parser("ledger")
    commands = ledger.add_subparsers(dest="command", required=True)
    commands.add_parser("capabilities")

    args, extra = parser.parse_known_args(arguments)
    if args.resource == "tag" and args.command == "update":
        raise ForgeError("unknown_command", "Unknown command: tag update.")
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if args.resource not in {"version", "check"} and args.data_dir is None:
        parser.error("the following arguments are required: --data-dir")
    return args


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def read_json_input():
    try:
        return json.load(sys.stdin.buffer, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON: {error}") from error


def read_blueprint():
    data = read_json_input()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The blueprint must be a JSON object.")

    violations = []
    name = data.get("name")
    if not isinstance(name, str) or not name:
        violations.append("name must be a non-empty string")

    requirement_sets = data.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        violations.append("requirement_sets must be a non-empty array")
    else:
        for index, requirement in enumerate(requirement_sets):
            path = f"requirement_sets[{index}]"
            if not isinstance(requirement, dict):
                violations.append(f"{path} must be an object")
                continue

            unsupported = requirement.keys() - {
                "resource_type", "resource_count", "capabilities"
            }
            if unsupported:
                violations.append(
                    f"{path} contains unsupported keys: {json.dumps(sorted(unsupported))}"
                )
            if not isinstance(requirement.get("resource_type"), str):
                violations.append(f"{path}.resource_type must be a string")
            count = requirement.get("resource_count")
            if type(count) is not int or count < 1:
                violations.append(f"{path}.resource_count must be a positive integer")
            if "capabilities" in requirement:
                capabilities = requirement["capabilities"]
                if not isinstance(capabilities, list) or any(
                    not isinstance(capability, str) for capability in capabilities
                ):
                    violations.append(f"{path}.capabilities must be an array of strings")

    if violations:
        raise ForgeError("validation_error", ". ".join(violations) + ".")
    return name, requirement_sets


def utc_timestamp():
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return created_at.removesuffix("+00:00") + "Z"


def create_blueprint(database, name, requirement_sets):
    identifier = str(uuid4())
    created_at = utc_timestamp()
    result = database.execute(
        """
        INSERT INTO blueprints (uuid, name, requirement_sets, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(name) DO NOTHING
        """,
        (
            identifier,
            name.encode("utf-8", errors="surrogatepass"),
            json.dumps(requirement_sets),
            created_at,
        ),
    )
    if result.rowcount == 0:
        raise ForgeError("conflict", f"A blueprint named {name!r} already exists.")
    return {
        "uuid": identifier,
        "name": name,
        "requirement_sets": requirement_sets,
        "created_at": created_at,
    }


def blueprint_from_row(row):
    identifier, name, requirement_sets, created_at = row
    return {
        "uuid": identifier,
        "name": name.decode("utf-8", errors="surrogatepass"),
        "requirement_sets": json.loads(requirement_sets),
        "created_at": created_at,
    }


def list_blueprints(database):
    rows = database.execute(
        """
        SELECT uuid, name, requirement_sets, created_at
        FROM blueprints
        ORDER BY created_at, name, uuid
        """
    )
    return [blueprint_from_row(row) for row in rows]


def get_blueprint(database, identifier, revision):
    if UUID_PATTERN.fullmatch(identifier):
        column, label, value = "uuid", "UUID", identifier
    else:
        require_revision(revision, (1, 2), "blueprint get-by-name")
        column, label = "name", "name"
        value = identifier.encode("utf-8", errors="surrogatepass")
    row = database.execute(
        f"SELECT uuid, name, requirement_sets, created_at FROM blueprints WHERE {column} = ?",
        (value,),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No blueprint matches {label} {identifier!r}.")
    return blueprint_from_row(row)


def delete_blueprint(database, identifier):
    result = database.execute("DELETE FROM blueprints WHERE uuid = ?", (identifier,))
    if result.rowcount == 0:
        raise ForgeError("not_found", f"No blueprint matches UUID {identifier!r}.")
    return {"deleted": 1}


def delete_by_names(database, names):
    requested_names = names.split(",")
    deleted_by_name = {}
    for name in dict.fromkeys(requested_names):
        result = database.execute(
            "DELETE FROM blueprints WHERE name = ?",
            (name.encode("utf-8", errors="surrogatepass"),),
        )
        deleted_by_name[name] = result.rowcount

    unresolved = [name for name in requested_names if not deleted_by_name[name]]
    if unresolved:
        names_detail = json.dumps(unresolved, ensure_ascii=False)
        raise ForgeError("not_found", f"No blueprints match names {names_detail}.")
    return {"deleted": sum(deleted_by_name.values())}


def read_allocation_blueprint_name():
    data = read_json_input()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The allocation must be a JSON object.")
    name = data.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name must be a non-empty string.")
    return name


def allocation_from_row(row, revision=MIN_REVISION):
    identifier, name, index, status, assignment_id, created_at, tenant_id = row
    allocation = {
        "uuid": identifier,
        "blueprint_name": name.decode("utf-8", errors="surrogatepass"),
        "requirement_set_index": index,
        "binding_status": status,
        "assignment_id": assignment_id,
        "created_at": created_at,
    }
    if revision >= (1, 1):
        allocation["tenant_id"] = (
            tenant_id.decode("utf-8", errors="surrogatepass") if tenant_id is not None else None
        )
    return allocation


def create_allocations(database, name):
    database.execute("BEGIN IMMEDIATE")
    encoded_name = name.encode("utf-8", errors="surrogatepass")
    blueprint = database.execute(
        "SELECT requirement_sets FROM blueprints WHERE name = ?", (encoded_name,)
    ).fetchone()
    if blueprint is None:
        raise ForgeError("not_found", f"No blueprint matches name {name!r}.")

    created_at = utc_timestamp()
    rows = []
    for index, requirement in enumerate(json.loads(blueprint[0])):
        count = 2 if "category=TYPE_A" in requirement.get("capabilities", []) else 1
        for _ in range(count):
            rows.append((str(uuid4()), encoded_name, index, "unbound", None, created_at, None))

    database.executemany(
        """
        INSERT INTO allocations (
            uuid, blueprint_name, requirement_set_index, binding_status, assignment_id,
            created_at, tenant_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    return [allocation_from_row(row) for row in rows]


def list_allocations(database, assignment, status, revision):
    query = """
        SELECT uuid, blueprint_name, requirement_set_index, binding_status, assignment_id,
               created_at, tenant_id
        FROM allocations
        WHERE 1 = 1
    """
    parameters = []
    for column, value in (("assignment_id", assignment), ("binding_status", status)):
        if value is not None:
            query += f" AND {column} = CAST(? AS TEXT)"
            parameters.append(value.encode("utf-8", errors="surrogatepass"))
    rows = database.execute(query + " ORDER BY created_at, uuid", parameters)
    return [allocation_from_row(row, revision) for row in rows]


def get_allocation(database, identifier, revision=MIN_REVISION):
    if identifier.isascii():
        row = database.execute(
            """
            SELECT uuid, blueprint_name, requirement_set_index, binding_status, assignment_id,
                   created_at, tenant_id
            FROM allocations WHERE uuid = ?
            """,
            (identifier,),
        ).fetchone()
        if row is not None:
            return allocation_from_row(row, revision)
    raise ForgeError("not_found", f"No allocation matches UUID {identifier!r}.")


def read_allocation_binding(revision):
    data = read_json_input()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The binding must be a JSON object.")
    tenant_id = None
    if "tenant_id" in data:
        require_revision(revision, (1, 1), "tenant_id in allocation bind")
        if not isinstance(data["tenant_id"], str):
            raise ForgeError("validation_error", "tenant_id must be a string.")
        tenant_id = data["tenant_id"].encode("utf-8", errors="surrogatepass")
    assignment_id = data.get("assignment_id")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id must be a non-empty string.")
    try:
        assignment_id.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ForgeError("validation_error", "assignment_id must be valid UTF-8.") from error

    operations = data.get("allocations")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations must be a non-empty object.")
    for identifier, operation in operations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Invalid operation for allocation {identifier!r}.")
    return assignment_id, operations, tenant_id


def bind_allocations(database, assignment_id, operations, tenant_id):
    database.execute("BEGIN IMMEDIATE")
    for identifier in operations:
        get_allocation(database, identifier)

    additions = [(assignment_id, uuid) for uuid, operation in operations.items() if operation == "add"]
    if additions:
        existing = database.execute(
            "SELECT 1 FROM allocations WHERE assignment_id = ? AND binding_status = 'bound' LIMIT 1",
            (assignment_id,),
        ).fetchone()
        if existing is not None:
            raise ForgeError("duplicate_assignment", f"Assignment {assignment_id!r} already has bound allocations.")
        database.executemany(
            "UPDATE allocations SET binding_status = 'bound', assignment_id = ? WHERE uuid = ?",
            additions,
        )

    database.executemany(
        """
        UPDATE allocations SET binding_status = 'unbound', assignment_id = NULL
        WHERE uuid = ? AND binding_status <> 'unbound'
        """,
        ((uuid,) for uuid, operation in operations.items() if operation == "remove"),
    )
    if tenant_id is not None:
        database.executemany(
            "UPDATE allocations SET tenant_id = ? WHERE uuid = ?",
            ((tenant_id, identifier) for identifier in operations),
        )
    return {"status": "accepted"}


def delete_allocations(database, assignment, ids):
    if assignment is not None:
        result = database.execute(
            "DELETE FROM allocations WHERE assignment_id = CAST(? AS TEXT)",
            (assignment.encode("utf-8", errors="surrogatepass"),),
        )
        return {"deleted": result.rowcount}

    identifiers = dict.fromkeys(ids.split(","))
    for identifier in identifiers:
        if not identifier or not identifier.isascii():
            raise ForgeError("not_found", f"No allocation matches UUID {identifier!r}.")
        result = database.execute("DELETE FROM allocations WHERE uuid = ?", (identifier,))
        if result.rowcount == 0:
            raise ForgeError("not_found", f"No allocation matches UUID {identifier!r}.")
    return {"deleted": len(identifiers)}


def add_missing_column(database, table, column, definition):
    # The table, column, and definition come from the schema declarations.
    columns = {row[1] for row in database.execute(f"PRAGMA table_info({table})")}
    if column in columns:
        return
    if database.in_transaction:
        database.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        return
    with database:
        database.execute("BEGIN IMMEDIATE")
        # Another command may have added the column before we acquired the lock.
        add_missing_column(database, table, column, definition)


def prepare_allocations(database):
    database.execute(
        """
        CREATE TABLE IF NOT EXISTS allocations (
            uuid TEXT PRIMARY KEY NOT NULL,
            blueprint_name BLOB NOT NULL,
            requirement_set_index INTEGER NOT NULL,
            binding_status TEXT NOT NULL,
            assignment_id TEXT,
            created_at TEXT NOT NULL,
            tenant_id BLOB
        )
        """
    )
    add_missing_column(database, "allocations", "tenant_id", "BLOB")


def read_unit():
    data = read_json_input()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "The unit must be a JSON object.")

    violations = []
    string_fields = ["category", "manufacturer", "host"]
    if "parent_uuid" in data:
        string_fields.append("parent_uuid")
    for field in string_fields:
        value = data.get(field)
        if not isinstance(value, str) or not value:
            violations.append(f"{field} must be a non-empty string")
    capacity = data.get("capacity")
    if type(capacity) is not int or capacity < 0:
        violations.append("capacity must be a non-negative integer")
    capabilities = data.get("capabilities", [])
    if not isinstance(capabilities, list) or any(
        not isinstance(capability, str) for capability in capabilities
    ):
        violations.append("capabilities must be an array of strings")
    for field in ("uuid", "status", "module_uuids", "created_at"):
        if field in data:
            violations.append(f"{field} is system-assigned")
    if violations:
        raise ForgeError("validation_error", ". ".join(violations) + ".")
    return (
        data["category"], data["manufacturer"], data["host"], capacity,
        data.get("parent_uuid"), sorted(set(capabilities)),
    )


def unit_from_row(row):
    (
        identifier, category, manufacturer, host, status, parent_uuid,
        module_uuids, capacity, created_at, capabilities,
    ) = row
    capacity = int(capacity)
    return {
        "uuid": identifier,
        "category": category.decode("utf-8", errors="surrogatepass"),
        "manufacturer": manufacturer.decode("utf-8", errors="surrogatepass"),
        "host": host.decode("utf-8", errors="surrogatepass"),
        "status": status,
        "parent_uuid": parent_uuid,
        "module_uuids": sorted(json.loads(module_uuids)),
        "capacity": capacity,
        "created_at": created_at,
        "capabilities": json.loads(capabilities),
        "reserved_capacity": capacity if status == "inactive" else 0,
    }


def get_unit(database, identifier):
    if identifier.isascii():
        row = database.execute(
            """
            SELECT uuid, category, manufacturer, host, status, parent_uuid,
                   module_uuids, capacity, created_at, capabilities
            FROM units WHERE uuid = ?
            """,
            (identifier,),
        ).fetchone()
        if row is not None:
            return unit_from_row(row)
    raise ForgeError("not_found", f"No unit matches UUID {identifier!r}.")


def create_unit(database, category, manufacturer, host, capacity, parent_uuid, capabilities):
    if parent_uuid is not None:
        get_unit(database, parent_uuid)

    row = (
        str(uuid4()),
        category.encode("utf-8", errors="surrogatepass"),
        manufacturer.encode("utf-8", errors="surrogatepass"),
        host.encode("utf-8", errors="surrogatepass"),
        "active",
        parent_uuid,
        "[]",
        str(capacity),
        utc_timestamp(),
        json.dumps(capabilities),
    )
    database.execute(
        """
        INSERT INTO units (
            uuid, category, manufacturer, host, status, parent_uuid,
            module_uuids, capacity, created_at, capabilities
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        row,
    )
    return unit_from_row(row)


def transition_unit(database, identifier, current_status, new_status):
    database.execute("BEGIN IMMEDIATE")
    unit = get_unit(database, identifier)
    if unit["status"] != current_status:
        raise ForgeError(
            "invalid_transition",
            f"Unit {identifier!r} cannot transition from {unit['status']!r} to {new_status!r}.",
        )
    database.execute("UPDATE units SET status = ? WHERE uuid = ?", (new_status, identifier))
    return get_unit(database, identifier)


def list_capabilities(database):
    rows = database.execute("SELECT capabilities FROM units WHERE status = 'active'")
    return sorted({capability for (capabilities,) in rows for capability in json.loads(capabilities)})


def read_unit_filters(args):
    filters = [
        (field, value)
        for field in ("category", "manufacturer", "host")
        for value in getattr(args, field)
    ]
    return filters + read_generic_filters(args.filter)


def read_generic_filters(expressions):
    filters = []
    for expression in expressions:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError("validation_error", f"Invalid filter {expression!r}. Expected key=value.")
        filters.append((field, value))
    return filters


def field_matches(resource, field, value):
    if field not in resource:
        return False
    actual = resource[field]
    if actual is None:
        return value == "null"
    if isinstance(actual, int):
        return str(actual) == value
    return actual == value


def list_units(database, filters):
    rows = database.execute(
        """
        SELECT uuid, category, manufacturer, host, status, parent_uuid,
               module_uuids, capacity, created_at, capabilities
        FROM units ORDER BY host, category, created_at, uuid
        """
    )
    units = map(unit_from_row, rows)
    return [unit for unit in units if all(field_matches(unit, field, value) for field, value in filters)]


def prepare_units(database):
    database.execute("PRAGMA foreign_keys = ON")
    # Store capacity as decimal text so it can exceed SQLite's integer range.
    database.execute(
        """
        CREATE TABLE IF NOT EXISTS units (
            uuid TEXT PRIMARY KEY NOT NULL,
            category BLOB NOT NULL,
            manufacturer BLOB NOT NULL,
            host BLOB NOT NULL,
            status TEXT NOT NULL,
            parent_uuid TEXT REFERENCES units(uuid),
            module_uuids TEXT NOT NULL,
            capacity TEXT NOT NULL,
            created_at TEXT NOT NULL,
            capabilities TEXT NOT NULL DEFAULT '[]'
        )
        """
    )
    add_missing_column(database, "units", "capabilities", "TEXT NOT NULL DEFAULT '[]'")


def run_unit(args, database):
    if args.command == "create":
        return create_unit(database, *read_unit())
    if args.command == "list":
        return {"units": list_units(database, read_unit_filters(args))}
    if args.command == "activate":
        return transition_unit(database, args.uuid, "inactive", "active")
    if args.command == "deactivate":
        return transition_unit(database, args.uuid, "active", "inactive")
    return get_unit(database, args.uuid)


def read_resource_input(resource, required_fields):
    data = read_json_input()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", f"The {resource} must be a JSON object.")
    for field in required_fields:
        value = data.get(field)
        if not isinstance(value, str) or not value:
            raise ForgeError("validation_error", f"{field} must be a non-empty string.")
    return data


def validate_image(image):
    if not isinstance(image, str) or not UUID_PATTERN.fullmatch(image):
        raise ForgeError("invalid_image", "The firmware image must be a lowercase UUID.")


def module_from_row(row):
    identifier, unit_uuid, component_type, firmware_image, created_at = row
    return {
        "uuid": identifier,
        "unit_uuid": unit_uuid,
        "component_type": component_type.decode("utf-8", errors="surrogatepass"),
        "firmware_image": firmware_image,
        "created_at": created_at,
    }


def create_module(database):
    data = read_resource_input("module", ("unit_uuid", "component_type"))
    firmware_image = data.get("firmware_image")
    if firmware_image is not None:
        validate_image(firmware_image)

    database.execute("BEGIN IMMEDIATE")
    unit = get_unit(database, data["unit_uuid"])
    identifier = str(uuid4())
    row = (
        identifier, unit["uuid"], data["component_type"].encode("utf-8", errors="surrogatepass"),
        firmware_image, utc_timestamp(),
    )
    database.execute(
        """
        INSERT INTO modules (uuid, unit_uuid, component_type, firmware_image, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        row,
    )
    database.execute(
        "UPDATE units SET module_uuids = ? WHERE uuid = ?",
        (json.dumps(sorted([*unit["module_uuids"], identifier])), unit["uuid"]),
    )
    return module_from_row(row)


def list_modules(database, filters):
    rows = database.execute(
        """
        SELECT uuid, unit_uuid, component_type, firmware_image, created_at
        FROM modules ORDER BY unit_uuid, created_at, uuid
        """
    )
    modules = map(module_from_row, rows)
    return [module for module in modules if all(field_matches(module, key, value) for key, value in filters)]


def get_module(database, identifier):
    if identifier.isascii():
        row = database.execute(
            """
            SELECT uuid, unit_uuid, component_type, firmware_image, created_at
            FROM modules WHERE uuid = ?
            """,
            (identifier,),
        ).fetchone()
        if row is not None:
            return module_from_row(row)
    raise ForgeError("not_found", f"No module matches UUID {identifier!r}.")


def flash_module(database, identifier, image):
    validate_image(image)
    database.execute("BEGIN IMMEDIATE")
    module = get_module(database, identifier)
    known_image = database.execute(
        "SELECT 1 FROM modules WHERE firmware_image = ? LIMIT 1", (image,)
    ).fetchone()
    if known_image is None:
        raise ForgeError("flash_failed", f"No module has firmware image {image!r}.")
    database.execute("UPDATE modules SET firmware_image = ? WHERE uuid = ?", (image, identifier))
    module["firmware_image"] = image
    return module


def tag_from_row(row):
    identifier, module_uuid, key, value, created_at = row
    return {
        "uuid": identifier,
        "module_uuid": module_uuid,
        "key": key.decode("utf-8", errors="surrogatepass"),
        "value": value.decode("utf-8", errors="surrogatepass"),
        "created_at": created_at,
    }


def create_tag(database):
    data = read_resource_input("tag", ("module_uuid", "key", "value"))
    module_uuid = data["module_uuid"]
    get_module(database, module_uuid)
    row = (
        str(uuid4()), module_uuid,
        data["key"].encode("utf-8", errors="surrogatepass"),
        data["value"].encode("utf-8", errors="surrogatepass"),
        utc_timestamp(),
    )
    result = database.execute(
        """
        INSERT INTO tags (uuid, module_uuid, key, value, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(module_uuid, key) DO NOTHING
        """,
        row,
    )
    if result.rowcount == 0:
        raise ForgeError("conflict", f"Module {module_uuid!r} already has tag key {data['key']!r}.")
    return tag_from_row(row)


def list_tags(database, module_uuid, key):
    if module_uuid is not None and not module_uuid.isascii():
        return []
    rows = database.execute(
        """
        SELECT uuid, module_uuid, key, value, created_at FROM tags
        WHERE (:module IS NULL OR module_uuid = :module)
          AND (:key IS NULL OR key = :key)
        ORDER BY module_uuid, key, uuid
        """,
        {
            "module": module_uuid,
            "key": key.encode("utf-8", errors="surrogatepass") if key is not None else None,
        },
    )
    return [tag_from_row(row) for row in rows]


def get_tag(database, identifier):
    if identifier.isascii():
        row = database.execute(
            "SELECT uuid, module_uuid, key, value, created_at FROM tags WHERE uuid = ?",
            (identifier,),
        ).fetchone()
        if row is not None:
            return tag_from_row(row)
    raise ForgeError("not_found", f"No tag matches UUID {identifier!r}.")


def delete_tag(database, identifier):
    if identifier.isascii():
        result = database.execute("DELETE FROM tags WHERE uuid = ?", (identifier,))
        if result.rowcount:
            return {"deleted": 1}
    raise ForgeError("not_found", f"No tag matches UUID {identifier!r}.")


def prepare_modules(database):
    database.execute(
        """
        CREATE TABLE IF NOT EXISTS modules (
            uuid TEXT PRIMARY KEY NOT NULL,
            unit_uuid TEXT NOT NULL REFERENCES units(uuid),
            component_type BLOB NOT NULL,
            firmware_image TEXT,
            created_at TEXT NOT NULL
        )
        """
    )


def prepare_tags(database):
    database.execute(
        """
        CREATE TABLE IF NOT EXISTS tags (
            uuid TEXT PRIMARY KEY NOT NULL,
            module_uuid TEXT NOT NULL REFERENCES modules(uuid),
            key BLOB NOT NULL,
            value BLOB NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (module_uuid, key)
        )
        """
    )


def run_module(args, database):
    if args.command == "create":
        return create_module(database)
    if args.command == "list":
        filters = [("unit_uuid", unit) for unit in args.unit] + read_generic_filters(args.filter)
        return {"modules": list_modules(database, filters)}
    if args.command == "flash":
        return flash_module(database, args.uuid, args.image)
    return get_module(database, args.uuid)


def run_tag(args, database):
    if args.command == "create":
        return create_tag(database)
    if args.command == "list":
        return {"tags": list_tags(database, args.module, args.key)}
    if args.command == "delete":
        return delete_tag(database, args.uuid)
    return get_tag(database, args.uuid)


def prepare_blueprints(database):
    # UTF-8 bytes preserve the lexicographic order of names, including escaped surrogates.
    database.execute(
        """
        CREATE TABLE IF NOT EXISTS blueprints (
            uuid TEXT PRIMARY KEY NOT NULL,
            name BLOB UNIQUE NOT NULL,
            requirement_sets TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )


def prepare_schema(database):
    prepare_blueprints(database)
    prepare_allocations(database)
    prepare_units(database)
    prepare_modules(database)
    prepare_tags(database)


def stored_schema_version(database):
    table = database.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forge_schema'"
    ).fetchone()
    if table is not None:
        row = database.execute("SELECT version FROM forge_schema WHERE id = 1").fetchone()
        if row is not None:
            return row[0]
    return None


def run_schema(args):
    path = args.data_dir / "forge.sqlite3"
    if args.command == "init":
        args.data_dir.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path)
    else:
        if not path.is_file():
            raise ForgeError("not_found", "The schema has not been initialized.")
        mode = "ro" if args.command == "version" else "rw"
        connection = sqlite3.connect(f"{path.absolute().as_uri()}?mode={mode}", uri=True)

    with closing(connection) as database, database:
        if args.command != "version":
            database.execute("PRAGMA foreign_keys = ON")
            database.execute("BEGIN IMMEDIATE")
        version = stored_schema_version(database)
        if args.command == "init":
            if version is not None:
                raise ForgeError("conflict", "The schema has already been initialized.")
            prepare_schema(database)
            database.execute(
                """
                CREATE TABLE IF NOT EXISTS forge_schema (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    version INTEGER NOT NULL
                )
                """
            )
            database.execute("INSERT INTO forge_schema (id, version) VALUES (1, ?)", (SCHEMA_HEAD,))
            return {"status": "created"}
        if version is None:
            raise ForgeError("not_found", "The schema has not been initialized.")
        if args.command == "version":
            if version < 1:
                raise ForgeError("validation_error", "The stored schema version must be positive.")
            return {"version": str(version)}
        if version == SCHEMA_HEAD:
            return {"status": "up_to_date", "version": str(SCHEMA_HEAD)}
        if version > SCHEMA_HEAD:
            raise ForgeError("conflict", f"Schema version {version} is newer than version {SCHEMA_HEAD}.")
        prepare_schema(database)
        database.execute("UPDATE forge_schema SET version = ? WHERE id = 1", (SCHEMA_HEAD,))
        return {"status": "upgraded", "version": str(SCHEMA_HEAD)}


def run(args, revision):
    if args.command == "create":
        if args.resource == "blueprint":
            name, requirement_sets = read_blueprint()
        elif args.resource == "allocation":
            name = read_allocation_blueprint_name()
    if args.command == "bind":
        assignment_id, operations, tenant_id = read_allocation_binding(revision)
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.data_dir / "forge.sqlite3")) as database:
        if args.resource in ("unit", "ledger", "module", "tag"):
            prepare_units(database)
            if args.resource == "ledger":
                return {"capabilities": list_capabilities(database)}
            if args.resource in ("module", "tag"):
                prepare_modules(database)
            if args.resource == "tag":
                prepare_tags(database)
            with database:
                if args.resource == "module":
                    return run_module(args, database)
                if args.resource == "tag":
                    return run_tag(args, database)
                return run_unit(args, database)
        prepare_blueprints(database)
        if args.resource == "allocation":
            prepare_allocations(database)
            with database:
                if args.command == "create":
                    return {"allocations": create_allocations(database, name)}
                if args.command == "list":
                    return {"allocations": list_allocations(database, args.assignment, args.status, revision)}
                if args.command == "bind":
                    return bind_allocations(database, assignment_id, operations, tenant_id)
                if args.command == "delete":
                    return delete_allocations(database, args.assignment, args.ids)
                return get_allocation(database, args.uuid, revision)
        with database:
            if args.command == "create":
                return create_blueprint(database, name, requirement_sets)
            if args.command == "list":
                return {"blueprints": list_blueprints(database)}
            if args.command == "get":
                return get_blueprint(database, args.identifier, revision)
            if args.names is not None:
                return delete_by_names(database, args.names)
            if not args.uuid.isascii():
                raise ForgeError("not_found", f"No blueprint matches UUID {args.uuid!r}.")
            return delete_blueprint(database, args.uuid)


def main():
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    revision = MIN_REVISION
    try:
        options, arguments = load_startup_options(sys.argv[1:])
    except ForgeError as error:
        result = {"error": error.category, "detail": error.detail}
        if error.category != "configuration_error":
            result["revision"] = format_revision(revision)
        print(json.dumps(result))
        return 1

    exit_code = 0
    try:
        revision, arguments = negotiate_revision(arguments)
        if options.scope not in {"project", "system"}:
            raise ForgeError("validation_error", f"Unknown scope {options.scope!r}. Expected project or system.")
        args = parse_arguments(arguments)
        if args.resource == "version":
            print(json.dumps({
                "max_revision": format_revision(MAX_REVISION),
                "min_revision": format_revision(MIN_REVISION),
            }))
            return 0
        operation = f"{args.resource}:{args.command}"
        if operation in PROTECTED_OPERATIONS:
            authorize_blueprint(operation, options)
        if args.resource == "check":
            result = check_readiness(options.rules_file)
            exit_code = int(result["status"] == "fail")
        elif args.resource == "schema":
            result = run_schema(args)
        else:
            result = run(args, revision)
    except ForgeError as error:
        result = {"error": error.category, "detail": error.detail}
        exit_code = 1
    except (OSError, sqlite3.Error) as error:
        result = {"error": "validation_error", "detail": str(error)}
        exit_code = 1
    result["revision"] = format_revision(revision)
    print(json.dumps(result))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
