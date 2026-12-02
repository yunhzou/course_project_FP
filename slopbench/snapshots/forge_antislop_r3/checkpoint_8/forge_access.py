"""Authorize protected operations and check the configured rules file format."""

from pathlib import Path

from forge_config import read_yaml_mapping
from forge_errors import ForgeError


PROTECTED_OPERATIONS = {"blueprint:create", "blueprint:delete"}


def authorize(operation: str, scope: str, role: str | None, rules_file: Path | None) -> None:
    if operation not in PROTECTED_OPERATIONS:
        return
    if scope == "system":
        raise ForgeError("forbidden", f"System scope is unsupported for {operation}")
    if rules_file is None:
        return

    rules = read_yaml_mapping(rules_file)
    if operation not in rules:
        return
    required_role = rules[operation]
    if not isinstance(required_role, str):
        raise ForgeError("configuration_error", f"Required role for {operation} must be a string")
    if role != required_role:
        raise ForgeError("forbidden", f"Role {required_role!r} is required for {operation}")


def rules_file_format(path: Path | None) -> tuple[bool, str]:
    if path is None:
        return True, "No rules file is configured"

    try:
        if not path.is_file():
            return False, f"Rules file does not exist: {path}"
        if path.suffix in (".yaml", ".yml"):
            return True, f"Rules file has a YAML extension: {path}"
        if path.suffix == ".json":
            return False, f"Rules file has a JSON extension: {path}"
        with path.open(encoding="utf-8") as source:
            first_line = next((line.lstrip() for line in source if line.strip()), "")
        if first_line.startswith("{"):
            return False, f"Rules file appears to be JSON: {path}"
    except (OSError, ValueError) as error:
        return False, f"Cannot inspect rules file {path}: {error}"
    return False, f"Rules file has an unrecognized format: {path}"


def check_readiness(rules_file: Path | None) -> dict[str, str | list[dict[str, str]]]:
    passed, detail = rules_file_format(rules_file)
    checks = [{"detail": detail, "name": "rules_file_format", "result": "pass" if passed else "fail"}]
    status = "pass" if all(check["result"] == "pass" for check in checks) else "fail"
    return {"status": status, "checks": checks}
