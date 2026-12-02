from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys
from uuid import uuid4

import yaml


LIST_FIELDS = {
    "unit": {"--category": "category", "--manufacturer": "manufacturer", "--host": "host", "--filter": None},
    "module": {"--unit": "unit_uuid", "--filter": None},
    "tag": {"--module": "module_uuid", "--key": "key"},
}
UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
REVISION_PATTERN = re.compile(r"([0-9]+)\.([0-9]+)")
MIN_REVISION = (1, 0)
MAX_REVISION = (1, 2)
SCHEMA_HEAD = 1
DATABASE_NAME = "blueprints.sqlite3"
PROTECTED_OPERATIONS = {
    "create": "blueprint:create",
    "delete": "blueprint:delete",
    "delete_by_names": "blueprint:delete",
}
COLLECTION_KEYS = {
    "list": "blueprints",
    "allocation_create": "allocations",
    "allocation_list": "allocations",
    "unit_list": "units",
    "module_list": "modules",
    "tag_list": "tags",
    "ledger_capabilities": "capabilities",
}


class ForgeError(Exception):
    def __init__(self, category, detail):
        super().__init__(detail)
        self.category = category


def format_revision(revision):
    major, minor = revision
    return f"{major}.{minor}"


def extract_global_options(arguments):
    globals_with_values = {
        "--config", "--data-dir", "--revision", "--role", "--rules-file", "--scope",
    }
    options = {}
    revisions = []
    operation = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        flag, separator, value = argument.partition("=")
        index += 1
        if flag not in globals_with_values:
            operation.append(argument)
            # These operands previously accepted a literal --data-dir as a value.
            if not separator and index < len(arguments) and arguments[index].partition("=")[0] == "--data-dir":
                resource, action = operation[:2] if len(operation) >= 2 else (None, None)
                if (action == "list" and flag in LIST_FIELDS.get(resource, ())) or (
                    (resource, action, flag) == ("module", "flash", "--image")
                ):
                    operation.append(arguments[index])
                    index += 1
            continue
        if not separator:
            value = None
            if index < len(arguments) and not arguments[index].startswith("--"):
                value = arguments[index]
                index += 1
        if flag == "--revision":
            revisions.append(value)
        else:
            options[flag] = value
    return options, revisions, operation


def negotiate_revision(values):
    revision = MIN_REVISION
    for value in values:
        if value is None:
            raise ForgeError("parse_error", "The --revision flag requires a value")
        if value == "latest":
            revision = MAX_REVISION
            continue

        match = REVISION_PATTERN.fullmatch(value)
        if match is None:
            raise ForgeError("parse_error", f"Invalid revision: {value!r}. Expected <major>.<minor>")
        revision = tuple(int(component) for component in match.groups())
        if not MIN_REVISION <= revision <= MAX_REVISION:
            raise ForgeError("unsupported_revision", f"Unsupported revision: {value!r}")

    return revision


def require_revision(revision, minimum, feature):
    if revision < minimum:
        raise ForgeError("revision_too_low", f"{feature} requires revision {format_revision(minimum)} or higher")


def read_yaml_mapping(path, description):
    try:
        with path.open(encoding="utf-8") as stream:
            document = yaml.safe_load(stream)
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
        raise ForgeError("configuration_error", f"Could not load {description} {str(path)!r}: {exc}") from exc

    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ForgeError("configuration_error", f"The {description} must contain a mapping")
    return document


def load_configuration(options, data_dir):
    config = {}
    if "--config" in options:
        config_path = options["--config"]
        if not config_path:
            raise ForgeError("configuration_error", "The --config flag requires a path")
        config = read_yaml_mapping(Path(config_path), "configuration file")

    if "rules_file" in config:
        rules_file = config["rules_file"]
        if not isinstance(rules_file, str) or not rules_file or "\x00" in rules_file:
            raise ForgeError("configuration_error", "rules_file must be a non-empty string path")

    enabled_plugins = config.get("enabled_plugins", [])
    if not isinstance(enabled_plugins, list) or not all(isinstance(name, str) for name in enabled_plugins):
        raise ForgeError("configuration_error", "enabled_plugins must be a list of strings")

    for name in enabled_plugins:
        if (
            data_dir is None
            or not name
            or name in {".", ".."}
            or Path(name).name != name
            or not (data_dir / "plugins" / name).is_dir()
        ):
            raise ForgeError("configuration_error", f"Unregistered plugin: {name!r}")

    rules_file = options.get("--rules-file", config.get("rules_file"))
    return Path(rules_file) if rules_file else None


def authorize(command, scope, role, rules_file):
    operation = PROTECTED_OPERATIONS.get(command)
    if operation is None:
        return
    if scope == "system":
        raise ForgeError("forbidden", f"System scope is unsupported for {operation}")
    if rules_file is None:
        return

    rules = read_yaml_mapping(rules_file, "rules file")
    if operation not in rules:
        return
    required_role = rules[operation]
    if not isinstance(required_role, str):
        raise ForgeError("configuration_error", f"The role required for {operation} must be a string")
    if role is None or role != required_role:
        raise ForgeError("forbidden", f"{operation} requires role {required_role!r}")


def check_rules_file_format(path):
    if path is None:
        return "pass", "No rules file is configured"
    try:
        if not path.is_file():
            return "fail", f"Rules file does not exist: {str(path)!r}"
        if path.suffix in {".yaml", ".yml"}:
            return "pass", "The rules file has a YAML extension"
        if path.suffix == ".json":
            return "fail", "The rules file has a JSON extension"
        with path.open(encoding="utf-8-sig") as stream:
            while chunk := stream.read(4096):
                content = chunk.lstrip()
                if content:
                    if content.startswith("{"):
                        return "fail", "The rules file appears to be JSON"
                    break
    except (OSError, ValueError) as exc:
        return "fail", f"Could not inspect the rules file: {exc}"
    return "fail", "The rules file format is unrecognized"


def check_readiness(rules_file):
    result, detail = check_rules_file_format(rules_file)
    checks = [{"name": "rules_file_format", "result": result, "detail": detail}]
    return {"status": result, "checks": checks}


def parse_args(data_dir, operation):
    if operation[:2] == ["tag", "update"]:
        raise ForgeError("unknown_command", "Unknown tag command: update")

    if operation == ["version"]:
        return data_dir, "version", None
    if operation == ["check", "readiness"]:
        return data_dir, "check_readiness", None
    if data_dir is None:
        raise ForgeError("validation_error", "The --data-dir flag requires a path")
    if len(operation) == 2 and operation[0] == "schema" and operation[1] in {"init", "version", "upgrade"}:
        return data_dir, f"schema_{operation[1]}", None

    if len(operation) >= 2 and operation[0] == "unit":
        _, command, *operands = operation
        if command == "create" and not operands:
            return data_dir, "unit_create", None
        if command in {"get", "activate", "deactivate"} and len(operands) == 1:
            return data_dir, f"unit_{command}", operands[0]
        if command == "list":
            return data_dir, "unit_list", parse_resource_filters("unit", operands)
        raise ForgeError("validation_error", "Invalid unit command or arguments")

    if len(operation) >= 2 and operation[0] in {"module", "tag"}:
        resource, command, *operands = operation
        if resource == "tag" and command == "update":
            raise ForgeError("unknown_command", "Unknown tag command: update")
        if command == "create" and not operands:
            return data_dir, f"{resource}_create", None
        if command == "get" and len(operands) == 1:
            return data_dir, f"{resource}_get", operands[0]
        if command == "list":
            return data_dir, f"{resource}_list", parse_resource_filters(resource, operands)
        if resource == "tag" and command == "delete" and len(operands) == 1:
            return data_dir, "tag_delete", operands[0]
        if resource == "module" and command == "flash":
            return data_dir, "module_flash", parse_module_flash(operands)
        raise ForgeError("validation_error", f"Invalid {resource} command or arguments")

    if operation and operation[0] == "ledger":
        if operation == ["ledger", "capabilities"]:
            return data_dir, "ledger_capabilities", None
        raise ForgeError("validation_error", "Invalid ledger command or arguments")

    if len(operation) >= 2 and operation[0] == "allocation":
        _, command, *operands = operation
        if command == "create" and not operands:
            return data_dir, "allocation_create", None
        if command == "get" and len(operands) == 1:
            return data_dir, "allocation_get", operands[0]
        if command == "list":
            return data_dir, "allocation_list", parse_allocation_filters(operands)
        if command == "bind" and not operands:
            return data_dir, "allocation_bind", None
        if command == "delete":
            mode, value = parse_allocation_delete(operands)
            return data_dir, mode, value
        raise ForgeError("validation_error", "Invalid allocation command or arguments")

    if len(operation) >= 2 and operation[0] == "blueprint":
        _, command, *operands = operation
        if command in {"create", "list"} and not operands:
            return data_dir, command, None
        if command == "get" and len(operands) == 1:
            return data_dir, command, operands[0]
        if command == "delete":
            if len(operands) == 2 and operands[0] == "--names":
                return data_dir, "delete_by_names", operands[1]
            if len(operands) == 1 and operands[0] != "--names":
                if operands[0].startswith("--names="):
                    return data_dir, "delete_by_names", operands[0].split("=", 1)[1]
                return data_dir, command, operands[0]

    raise ForgeError("validation_error", "Invalid blueprint command or arguments")


def parse_resource_filters(resource, operands):
    fields = LIST_FIELDS[resource]
    filters = []
    arguments = iter(operands)
    for argument in arguments:
        flag, separator, value = argument.partition("=")
        if flag not in fields:
            raise ForgeError("validation_error", f"Unknown {resource} list option: {flag!r}")
        if not separator:
            value = next(arguments, None)
            if value is None:
                raise ForgeError("validation_error", f"{flag} requires a value")
        if flag == "--filter":
            field, separator, value = value.partition("=")
            if not separator:
                raise ForgeError("validation_error", "--filter requires a key=value expression")
        else:
            field = fields[flag]
        filters.append((field, value))
    return filters


def validate_image(image):
    if not isinstance(image, str) or not UUID_PATTERN.fullmatch(image):
        raise ForgeError("invalid_image", "Firmware image must be a lowercase UUID")


def parse_module_flash(operands):
    if len(operands) == 3 and operands[1] == "--image":
        module_uuid, _, image = operands
    elif len(operands) == 2 and operands[1].startswith("--image="):
        module_uuid, image_option = operands
        image = image_option.split("=", 1)[1]
    else:
        raise ForgeError("validation_error", "Supply a module UUID and --image")
    validate_image(image)
    return module_uuid, image


def parse_allocation_delete(operands):
    modes = {"--assignment": "allocation_delete_assignment", "--ids": "allocation_delete_ids"}
    if operands:
        flag, separator, value = operands[0].partition("=")
        if flag in modes:
            if separator and len(operands) == 1:
                return modes[flag], value
            if not separator and len(operands) == 2 and not operands[1].startswith("--"):
                return modes[flag], operands[1]
    raise ForgeError("validation_error", "Supply exactly one of --assignment or --ids with a value")


def parse_allocation_filters(operands):
    fields = {"--assignment": "assignment_id", "--status": "binding_status"}
    filters = {}
    arguments = iter(operands)
    for argument in arguments:
        flag, separator, value = argument.partition("=")
        if flag not in fields:
            raise ForgeError("validation_error", f"Unknown allocation list option: {flag!r}")
        if not separator:
            value = next(arguments, None)
            if value is None or value.partition("=")[0] in fields:
                raise ForgeError("validation_error", f"{flag} requires a value")
        filters[fields[flag]] = value
    return filters


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def read_json():
    try:
        return json.load(sys.stdin.buffer, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ForgeError("validation_error", f"Invalid JSON: {exc}") from exc


def read_unit():
    payload = read_json()
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Unit input must be a JSON object")

    errors = []
    for field in ("category", "manufacturer", "host"):
        value = payload.get(field)
        if not isinstance(value, str) or not value:
            errors.append(f"{field} must be present and a non-empty string")

    capacity = payload.get("capacity")
    if type(capacity) is not int or capacity < 0:
        errors.append("capacity must be present and a non-negative integer")

    parent_uuid = payload.get("parent_uuid")
    if "parent_uuid" in payload and (not isinstance(parent_uuid, str) or not parent_uuid):
        errors.append("parent_uuid must be a non-empty string when provided")

    capabilities = payload.get("capabilities", [])
    if not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities):
        errors.append("capabilities must be an array of strings")

    for field in ("uuid", "status", "module_uuids", "created_at"):
        if field in payload:
            errors.append(f"{field} is system-assigned")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors))

    return {
        "category": payload["category"],
        "manufacturer": payload["manufacturer"],
        "host": payload["host"],
        "capacity": capacity,
        "parent_uuid": parent_uuid,
        "capabilities": sorted(set(capabilities)),
    }


def unit_from_document(document):
    unit = json.loads(document)
    unit.setdefault("capabilities", [])
    unit.setdefault("reserved_capacity", unit["capacity"] if unit["status"] == "inactive" else 0)
    return unit


def get_unit(db, unit_uuid):
    if unit_uuid.isascii():
        row = db.execute("SELECT document FROM units WHERE uuid = ?", (unit_uuid,)).fetchone()
        if row is not None:
            return unit_from_document(row[0])
    raise ForgeError("not_found", f"Unit not found: {unit_uuid!r}")


def create_unit(db, fields):
    if fields["parent_uuid"] is not None:
        get_unit(db, fields["parent_uuid"])

    unit = {
        "uuid": str(uuid4()),
        **fields,
        "status": "active",
        "module_uuids": [],
        "created_at": utc_timestamp(),
    }
    document = {**unit, "reserved_capacity": 0}
    db.execute("INSERT INTO units (uuid, document) VALUES (?, ?)", (unit["uuid"], json.dumps(document)))
    return {key: value for key, value in unit.items() if key != "capabilities"}


def transition_unit(db, unit_uuid, current_status, new_status):
    unit = get_unit(db, unit_uuid)
    if unit["status"] != current_status:
        raise ForgeError("invalid_transition", f"Cannot transition unit from {unit['status']} to {new_status}")

    unit["status"] = new_status
    unit["reserved_capacity"] = unit["capacity"] if new_status == "inactive" else 0
    db.execute("UPDATE units SET document = ? WHERE uuid = ?", (json.dumps(unit), unit_uuid))
    return unit


def matches_field(record, field, value):
    if field not in record:
        return False
    current = record[field]
    if current is None:
        return value == "null"
    if isinstance(current, str) or type(current) is int:
        return str(current) == value
    return False


def read_units(db):
    return (unit_from_document(row[0]) for row in db.execute("SELECT document FROM units"))


def list_units(db, filters):
    return sorted(
        (unit for unit in read_units(db) if all(matches_field(unit, field, value) for field, value in filters)),
        key=lambda unit: (unit["host"], unit["category"], unit["created_at"], unit["uuid"]),
    )


def ledger_capabilities(db):
    capabilities = set()
    for unit in read_units(db):
        if unit["status"] == "active":
            capabilities.update(unit["capabilities"])
    return sorted(capabilities)


def read_resource_input(resource, *required_fields):
    payload = read_json()
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", f"{resource.capitalize()} input must be a JSON object")

    for field in required_fields:
        if not isinstance(payload.get(field), str) or not payload[field]:
            raise ForgeError("validation_error", f"{field} must be present and a non-empty string")
    return payload


def resource_from_row(cursor, row):
    # Free-form JSON strings can contain escaped surrogates that SQLite TEXT bindings reject.
    return {
        column[0]: value.decode("utf-8", errors="surrogatepass") if isinstance(value, bytes) else value
        for column, value in zip(cursor.description, row)
    }


def get_resource(db, resource, resource_uuid):
    if resource_uuid.isascii():
        cursor = db.cursor()
        cursor.row_factory = resource_from_row
        row = cursor.execute(f"SELECT * FROM {resource}s WHERE uuid = ?", (resource_uuid,)).fetchone()
        if row is not None:
            return row
    raise ForgeError("not_found", f"{resource.capitalize()} not found: {resource_uuid!r}")


def list_resources(db, query, filters):
    cursor = db.cursor()
    cursor.row_factory = resource_from_row
    return [
        record for record in cursor.execute(query)
        if all(matches_field(record, field, value) for field, value in filters)
    ]


def create_module(db, unit_uuid, component_type, firmware_image):
    unit = get_unit(db, unit_uuid)
    module = {
        "uuid": str(uuid4()),
        "unit_uuid": unit_uuid,
        "component_type": component_type,
        "firmware_image": firmware_image,
        "created_at": utc_timestamp(),
    }
    db.execute(
        """INSERT INTO modules (uuid, unit_uuid, component_type, firmware_image, created_at)
           VALUES (:uuid, :unit_uuid, :component_type, :firmware_image, :created_at)""",
        {**module, "component_type": component_type.encode("utf-8", errors="surrogatepass")},
    )
    unit["module_uuids"] = sorted([*unit.get("module_uuids", []), module["uuid"]])
    db.execute("UPDATE units SET document = ? WHERE uuid = ?", (json.dumps(unit), unit_uuid))
    return module


def flash_module(db, module_uuid, image):
    module = get_resource(db, "module", module_uuid)
    if db.execute("SELECT 1 FROM modules WHERE firmware_image = ? LIMIT 1", (image,)).fetchone() is None:
        raise ForgeError("flash_failed", f"Firmware image not found: {image!r}")

    db.execute("UPDATE modules SET firmware_image = ? WHERE uuid = ?", (image, module_uuid))
    module["firmware_image"] = image
    return module


def create_tag(db, module_uuid, key, value):
    get_resource(db, "module", module_uuid)
    tag = {
        "uuid": str(uuid4()),
        "module_uuid": module_uuid,
        "key": key,
        "value": value,
        "created_at": utc_timestamp(),
    }
    result = db.execute(
        """INSERT INTO tags (uuid, module_uuid, key, value, created_at)
           VALUES (:uuid, :module_uuid, :key, :value, :created_at)
           ON CONFLICT (module_uuid, key) DO NOTHING""",
        {
            **tag,
            "key": key.encode("utf-8", errors="surrogatepass"),
            "value": value.encode("utf-8", errors="surrogatepass"),
        },
    )
    if not result.rowcount:
        raise ForgeError("conflict", f"Tag key already exists on this module: {key!r}")
    return tag


def delete_tag(db, tag_uuid):
    if tag_uuid.isascii() and db.execute("DELETE FROM tags WHERE uuid = ?", (tag_uuid,)).rowcount:
        return {"deleted": 1}
    raise ForgeError("not_found", f"Tag not found: {tag_uuid!r}")


def read_blueprint():
    blueprint = read_json()
    if not isinstance(blueprint, dict):
        raise ForgeError("validation_error", "Blueprint input must be a JSON object")

    errors = []
    name = blueprint.get("name")
    if not isinstance(name, str) or not name:
        errors.append("name must be present and a non-empty string")

    requirement_sets = blueprint.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        errors.append("requirement_sets must be present and a non-empty array")
    else:
        for index, requirement in enumerate(requirement_sets):
            path = f"requirement_sets[{index}]"
            if not isinstance(requirement, dict):
                errors.append(f"{path} must be an object")
                continue

            supported_keys = {"resource_type", "resource_count", "capabilities"}
            for key in requirement:
                if key not in supported_keys:
                    errors.append(f"{path} contains unsupported key {key!r}")

            if not isinstance(requirement.get("resource_type"), str):
                errors.append(f"{path}.resource_type must be present and a string")

            count = requirement.get("resource_count")
            if type(count) is not int or count < 1:
                errors.append(f"{path}.resource_count must be present and a positive integer")

            if "capabilities" in requirement:
                capabilities = requirement["capabilities"]
                if not isinstance(capabilities, list) or not all(
                    isinstance(capability, str) for capability in capabilities
                ):
                    errors.append(f"{path}.capabilities must be an array of strings")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors))

    return name, requirement_sets


def create_blueprint(db, name, requirement_sets):
    # Store the lookup key as bytes so escaped surrogates in JSON names are preserved.
    name_key = name.encode("utf-8", errors="surrogatepass")
    if db.execute("SELECT 1 FROM blueprints WHERE name = ?", (name_key,)).fetchone():
        raise ForgeError("conflict", f"Blueprint name already exists: {name!r}")

    blueprint = {
        "uuid": str(uuid4()),
        "name": name,
        "requirement_sets": requirement_sets,
        "created_at": utc_timestamp(),
    }
    db.execute(
        "INSERT INTO blueprints (uuid, name, document) VALUES (?, ?, ?)",
        (blueprint["uuid"], name_key, json.dumps(blueprint)),
    )
    return blueprint


def utc_timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_allocation_blueprint_name():
    payload = read_json()
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Allocation input must be a JSON object")
    name = payload.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name must be present and a non-empty string")
    return name


def read_allocation_binding(revision):
    payload = read_json()
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Binding input must be a JSON object")

    tenant_id = None
    if "tenant_id" in payload:
        require_revision(revision, (1, 1), "tenant_id in allocation bind")
        tenant_id = payload["tenant_id"]
        if not isinstance(tenant_id, str):
            raise ForgeError("validation_error", "tenant_id must be a string when provided")

    assignment_id = payload.get("assignment_id")
    allocations = payload.get("allocations")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id must be present and a non-empty string")
    if not isinstance(allocations, dict) or not allocations:
        raise ForgeError("validation_error", "allocations must be present and a non-empty object")

    for allocation_id, operation in allocations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Invalid operation for allocation {allocation_id!r}")
    return assignment_id, allocations, tenant_id


def create_allocations(db, blueprint_name):
    name_key = blueprint_name.encode("utf-8", errors="surrogatepass")
    row = db.execute("SELECT document FROM blueprints WHERE name = ?", (name_key,)).fetchone()
    if row is None:
        raise ForgeError("not_found", f"Blueprint not found: {blueprint_name!r}")

    created_at = utc_timestamp()
    allocations = []
    for index, requirement in enumerate(json.loads(row[0])["requirement_sets"]):
        count = 2 if "category=TYPE_A" in requirement.get("capabilities", []) else 1
        for _ in range(count):
            allocations.append({
                "uuid": str(uuid4()),
                "blueprint_name": blueprint_name,
                "requirement_set_index": index,
                "binding_status": "unbound",
                "assignment_id": None,
                "created_at": created_at,
            })

    db.executemany(
        """INSERT INTO allocations
            (uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at)
            VALUES (:uuid, :blueprint_name, :requirement_set_index, :binding_status,
                    :assignment_id, :created_at)""",
        ({**allocation, "blueprint_name": name_key} for allocation in allocations),
    )
    return allocations


def allocation_response(allocation, revision):
    if revision < (1, 1):
        allocation.pop("tenant_id")
    return allocation


def discover_allocations(db, command, operand, revision):
    cursor = db.cursor()
    cursor.row_factory = resource_from_row
    if command == "allocation_get":
        if operand.isascii():
            row = cursor.execute("SELECT * FROM allocations WHERE uuid = ?", (operand,)).fetchone()
            if row is not None:
                return allocation_response(row, revision)
        raise ForgeError("not_found", f"Allocation not found: {operand!r}")

    rows = cursor.execute("SELECT * FROM allocations ORDER BY created_at, uuid")
    return [
        allocation_response(row, revision)
        for row in rows
        if all(row[field] == value for field, value in operand.items())
    ]


def require_allocations(db, allocation_ids):
    for allocation_id in allocation_ids:
        if not allocation_id.isascii() or db.execute(
            "SELECT 1 FROM allocations WHERE uuid = ?", (allocation_id,)
        ).fetchone() is None:
            raise ForgeError("not_found", f"Allocation not found: {allocation_id!r}")


def bind_allocations(db, assignment_id, allocations, tenant_id):
    require_allocations(db, allocations)
    if "add" in allocations.values() and db.execute(
        "SELECT 1 FROM allocations WHERE assignment_id = ? AND binding_status = 'bound' LIMIT 1",
        (assignment_id,),
    ).fetchone() is not None:
        raise ForgeError("duplicate_assignment", f"Assignment already has bound allocations: {assignment_id!r}")

    tenant_key = tenant_id.encode("utf-8", errors="surrogatepass") if tenant_id is not None else None
    db.executemany(
        """UPDATE allocations SET binding_status = 'bound', assignment_id = ?,
               tenant_id = COALESCE(?, tenant_id) WHERE uuid = ?""",
        ((assignment_id, tenant_key, allocation_id) for allocation_id, operation in allocations.items()
         if operation == "add"),
    )
    db.executemany(
        """UPDATE allocations SET binding_status = 'unbound', assignment_id = NULL,
               tenant_id = COALESCE(?, tenant_id)
           WHERE uuid = ? AND (binding_status <> 'unbound' OR ? IS NOT NULL)""",
        ((tenant_key, allocation_id, tenant_key) for allocation_id, operation in allocations.items()
         if operation == "remove"),
    )
    return {"status": "accepted"}


def delete_allocations(db, command, operand):
    if command == "allocation_delete_assignment":
        deleted = db.execute("DELETE FROM allocations WHERE assignment_id = ?", (operand,))
    else:
        allocation_ids = dict.fromkeys(operand.split(","))
        require_allocations(db, allocation_ids)
        deleted = db.executemany(
            "DELETE FROM allocations WHERE uuid = ?", ((allocation_id,) for allocation_id in allocation_ids)
        )
    return {"deleted": deleted.rowcount}


def delete_by_names(db, names):
    missing = []
    identifiers = set()
    for name in names:
        row = db.execute(
            "SELECT uuid FROM blueprints WHERE name = ?",
            (name.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            missing.append(name)
        else:
            identifiers.add(row[0])

    if missing:
        raise ForgeError("not_found", f"Blueprint names not found: {missing!r}")

    db.executemany("DELETE FROM blueprints WHERE uuid = ?", ((uuid,) for uuid in identifiers))
    return {"deleted": len(identifiers)}


def ensure_allocations_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS allocations (
        uuid TEXT PRIMARY KEY,
        blueprint_name BLOB NOT NULL,
        requirement_set_index INTEGER NOT NULL,
        binding_status TEXT NOT NULL,
        assignment_id TEXT,
        created_at TEXT NOT NULL,
        tenant_id BLOB
    )""")

    if not any(column[1] == "tenant_id" for column in db.execute("PRAGMA table_info(allocations)")):
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        # Another process may have migrated the table while we waited for the write lock.
        if not any(column[1] == "tenant_id" for column in db.execute("PRAGMA table_info(allocations)")):
            db.execute("ALTER TABLE allocations ADD COLUMN tenant_id BLOB")


def ensure_tables(db, command=None):
    db.execute("""CREATE TABLE IF NOT EXISTS blueprints (
        uuid TEXT PRIMARY KEY,
        name BLOB NOT NULL UNIQUE,
        document TEXT NOT NULL
    )""")

    if command is None or command.startswith("allocation_"):
        ensure_allocations_table(db)

    if command is None or command.startswith("unit_") or command in {"ledger_capabilities", "module_create"}:
        db.execute("""CREATE TABLE IF NOT EXISTS units (
            uuid TEXT PRIMARY KEY,
            document TEXT NOT NULL
        )""")

    if command is None or command.startswith("module_") or command == "tag_create":
        db.execute("""CREATE TABLE IF NOT EXISTS modules (
            uuid TEXT PRIMARY KEY,
            unit_uuid TEXT NOT NULL,
            component_type BLOB NOT NULL,
            firmware_image TEXT,
            created_at TEXT NOT NULL
        )""")

    if command is None or command.startswith("tag_"):
        db.execute("""CREATE TABLE IF NOT EXISTS tags (
            uuid TEXT PRIMARY KEY,
            module_uuid TEXT NOT NULL,
            key BLOB NOT NULL,
            value BLOB NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (module_uuid, key)
        )""")


def read_schema_version(db):
    table = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forge_schema'").fetchone()
    if table is None:
        return None
    row = db.execute("SELECT version FROM forge_schema WHERE id = 1").fetchone()
    return row[0] if row else None


def run_schema_command(data_dir, command):
    database = data_dir / DATABASE_NAME
    if command == "schema_init":
        data_dir.mkdir(parents=True, exist_ok=True)
        mode = "rwc"
    else:
        if not database.exists():
            raise ForgeError("not_found", "The schema has not been initialized")
        mode = "ro" if command == "schema_version" else "rw"

    uri = f"{database.absolute().as_uri()}?mode={mode}"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db, db:
        if command != "schema_version":
            db.execute("BEGIN IMMEDIATE")
        version = read_schema_version(db)

        if command == "schema_init":
            if version is not None:
                raise ForgeError("conflict", "The schema already exists")
            ensure_tables(db)
            db.execute("""CREATE TABLE IF NOT EXISTS forge_schema (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                version INTEGER NOT NULL
            )""")
            db.execute("INSERT INTO forge_schema (id, version) VALUES (1, ?)", (SCHEMA_HEAD,))
            return {"status": "created"}

        if version is None:
            raise ForgeError("not_found", "The schema has not been initialized")
        if command == "schema_version":
            return {"version": str(version)}
        if version >= SCHEMA_HEAD:
            return {"status": "up_to_date", "version": str(version)}

        ensure_tables(db)
        db.execute("UPDATE forge_schema SET version = ? WHERE id = 1", (SCHEMA_HEAD,))
        return {"status": "upgraded", "version": str(SCHEMA_HEAD)}


def get_blueprint(db, identifier, by_name):
    if by_name:
        name_key = identifier.encode("utf-8", errors="surrogatepass")
        row = db.execute("SELECT document FROM blueprints WHERE name = ?", (name_key,)).fetchone()
    else:
        row = db.execute("SELECT document FROM blueprints WHERE uuid = ?", (identifier,)).fetchone()
    if row is None:
        raise ForgeError("not_found", f"Blueprint not found: {identifier!r}")
    return json.loads(row[0])


def run_command(data_dir, command, operand, revision):
    if command == "create":
        name, requirement_sets = read_blueprint()
    elif command == "allocation_create":
        blueprint_name = read_allocation_blueprint_name()
    elif command == "allocation_bind":
        binding = read_allocation_binding(revision)
    elif command == "get":
        by_name = UUID_PATTERN.fullmatch(operand) is None
        if by_name:
            require_revision(revision, (1, 2), "blueprint get-by-name")
    elif command == "unit_create":
        unit_fields = read_unit()
    elif command == "module_create":
        module_fields = read_resource_input("module", "unit_uuid", "component_type")
        image = module_fields.get("firmware_image")
        if image is not None:
            validate_image(image)
        operand = (module_fields["unit_uuid"], module_fields["component_type"], image)
    elif command == "tag_create":
        tag_fields = read_resource_input("tag", "module_uuid", "key", "value")
        operand = (tag_fields["module_uuid"], tag_fields["key"], tag_fields["value"])

    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data_dir / DATABASE_NAME, timeout=30)) as db, db:
        ensure_tables(db, command)

        if not db.in_transaction and command in {
            "create", "delete", "delete_by_names", "allocation_create", "allocation_bind",
            "allocation_delete_assignment", "allocation_delete_ids", "unit_create",
            "unit_activate", "unit_deactivate", "module_create", "module_flash", "tag_create", "tag_delete",
        }:
            db.execute("BEGIN IMMEDIATE")

        if command == "unit_create":
            return create_unit(db, unit_fields)

        if command == "unit_get":
            return get_unit(db, operand)

        if command == "unit_list":
            return list_units(db, operand)

        if command == "unit_activate":
            return transition_unit(db, operand, "inactive", "active")

        if command == "unit_deactivate":
            return transition_unit(db, operand, "active", "inactive")

        if command == "ledger_capabilities":
            return ledger_capabilities(db)

        if command == "module_create":
            return create_module(db, *operand)

        if command == "module_get":
            return get_resource(db, "module", operand)

        if command == "module_list":
            return list_resources(db, "SELECT * FROM modules ORDER BY unit_uuid, created_at, uuid", operand)

        if command == "module_flash":
            return flash_module(db, *operand)

        if command == "tag_create":
            return create_tag(db, *operand)

        if command == "tag_get":
            return get_resource(db, "tag", operand)

        if command == "tag_list":
            return list_resources(db, "SELECT * FROM tags ORDER BY module_uuid, key, uuid", operand)

        if command == "tag_delete":
            return delete_tag(db, operand)

        if command == "allocation_create":
            return create_allocations(db, blueprint_name)

        if command == "allocation_bind":
            return bind_allocations(db, *binding)

        if command in {"allocation_delete_assignment", "allocation_delete_ids"}:
            return delete_allocations(db, command, operand)

        if command in {"allocation_list", "allocation_get"}:
            return discover_allocations(db, command, operand, revision)

        if command == "create":
            return create_blueprint(db, name, requirement_sets)

        if command == "list":
            rows = db.execute("SELECT document FROM blueprints")
            return sorted(
                (json.loads(row[0]) for row in rows),
                key=lambda item: (item["created_at"], item["name"], item["uuid"]),
            )

        if command == "delete_by_names":
            return delete_by_names(db, operand.split(","))

        if command == "get":
            return get_blueprint(db, operand, by_name)

        if operand.isascii() and db.execute("DELETE FROM blueprints WHERE uuid = ?", (operand,)).rowcount:
            return {"deleted": 1}

        raise ForgeError("not_found", f"Blueprint not found: {operand!r}")


def main():
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)

    options, revisions, operation = extract_global_options(sys.argv[1:])
    data_path = options.get("--data-dir")
    data_dir = Path(data_path) if data_path else None
    try:
        rules_file = load_configuration(options, data_dir)
    except (ForgeError, OSError, ValueError) as exc:
        print(json.dumps({"error": "configuration_error", "detail": str(exc)}))
        return 1

    revision = MIN_REVISION
    try:
        revision = negotiate_revision(revisions)
        scope = options.get("--scope", "project")
        if scope not in {"project", "system"}:
            raise ForgeError("validation_error", f"Unrecognized scope: {scope!r}")
        if "--role" in options and options["--role"] is None:
            raise ForgeError("validation_error", "The --role flag requires a value")
        if "--rules-file" in options and rules_file is None:
            raise ForgeError("validation_error", "The --rules-file flag requires a path")
        if "--data-dir" in options and data_dir is None:
            raise ForgeError("validation_error", "The --data-dir flag requires a path")

        data_dir, command, operand = parse_args(data_dir, operation)
        if command == "version":
            print(json.dumps({"max_revision": format_revision(MAX_REVISION), "min_revision": format_revision(MIN_REVISION)}))
            return 0

        authorize(command, scope, options.get("--role"), rules_file)
        if command == "check_readiness":
            result = check_readiness(rules_file)
        elif command.startswith("schema_"):
            result = run_schema_command(data_dir, command)
        else:
            result = run_command(data_dir, command, operand, revision)
    except ForgeError as exc:
        print(json.dumps({"error": exc.category, "detail": str(exc), "revision": format_revision(revision)}))
        return 1
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        print(json.dumps({"error": "validation_error", "detail": str(exc), "revision": format_revision(revision)}))
        return 1

    if command in COLLECTION_KEYS:
        result = {COLLECTION_KEYS[command]: result}
    print(json.dumps({**result, "revision": format_revision(revision)}))
    return int(command == "check_readiness" and result["status"] == "fail")


if __name__ == "__main__":
    sys.exit(main())
