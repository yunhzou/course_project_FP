"""Evaluate blueprint access policies and report rules file readiness."""

from pathlib import Path
from typing import Any

from blueprints import ForgeError
from configuration import load_yaml_mapping

PROTECTED_OPERATIONS = {"blueprint:create", "blueprint:delete"}


def authorize(operation: str, rules_file: Path | None, role: str | None, scope: str) -> None:
    if operation not in PROTECTED_OPERATIONS:
        return
    if scope == "system":
        raise ForgeError("forbidden", f"System scope is unsupported for {operation}")
    if rules_file is None:
        return

    rules = load_yaml_mapping(rules_file)
    if operation not in rules:
        return
    required_role = rules[operation]
    if not isinstance(required_role, str):
        raise ForgeError("configuration_error", f"The role for {operation} must be a string")
    if role != required_role:
        raise ForgeError("forbidden", f"{operation} requires role {required_role!r}")


def rules_file_format(path: Path | None) -> tuple[str, str]:
    if path is None:
        return "pass", "No rules file configured"
    if not path.is_file():
        return "fail", f"Rules file does not exist: {path}"

    extension = path.suffix.lower()
    if extension in {".yaml", ".yml"}:
        return "pass", "Rules file uses a YAML extension"
    if extension == ".json":
        return "fail", "Rules file uses JSON format"

    try:
        with path.open(encoding="utf-8") as stream:
            first = next(filter(None, map(str.lstrip, stream)), "")
    except (OSError, UnicodeError) as error:
        return "fail", f"Could not read rules file: {error}"
    if first.startswith("{"):
        return "fail", "Rules file uses JSON format"
    return "fail", "Rules file format is unrecognized"


def readiness(rules_file: Path | None) -> dict[str, Any]:
    result, detail = rules_file_format(rules_file)
    checks = [{"name": "rules_file_format", "result": result, "detail": detail}]
    return {
        "status": "pass" if all(check["result"] == "pass" for check in checks) else "fail",
        "checks": checks,
    }
