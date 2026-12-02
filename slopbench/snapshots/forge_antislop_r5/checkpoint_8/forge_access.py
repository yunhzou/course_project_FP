"""Blueprint authorization and rules-file readiness checks."""

from pathlib import Path

from forge_config import read_yaml_mapping
from forge_input import ForgeError


def authorize_blueprint(
    command: str, scope: str, role: str | None, rules_file: Path | None
) -> None:
    operation = f"blueprint:{command}"
    if scope == "system":
        raise ForgeError("forbidden", f"{operation} does not support system scope")
    if rules_file is None:
        return

    rules = read_yaml_mapping(rules_file, "rules file")
    if operation not in rules:
        return
    required_role = rules[operation]
    if not isinstance(required_role, str):
        raise ForgeError("configuration_error", f"The required role for {operation} must be a string")
    if role != required_role:
        raise ForgeError("forbidden", f"{operation} requires role {required_role!r}")


def check_rules_file(path: Path | None) -> tuple[bool, str]:
    if path is None:
        return True, "No rules file is configured"
    if not path.is_file():
        return False, f"Rules file does not exist or is not a file ({path})"

    match path.suffix.lower():
        case ".yaml" | ".yml":
            return True, "Rules file has a YAML extension"
        case ".json":
            return False, "Rules file has a JSON extension"

    try:
        with path.open(encoding="utf-8-sig") as source:
            first = next((line.lstrip()[0] for line in source if line.strip()), "")
    except (OSError, UnicodeError) as error:
        return False, f"Unable to inspect the rules file ({error})"
    if first == "{":
        return False, "Rules file starts with a JSON object"
    return False, "Rules file must have a .yaml or .yml extension"
