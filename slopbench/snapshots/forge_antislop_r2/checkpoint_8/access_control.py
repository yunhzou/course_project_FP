"""Authorize protected operations and report rules file readiness."""

from pathlib import Path
from typing import Literal, TypedDict

from forge_config import read_yaml_mapping
from forge_input import ForgeError


PROTECTED_BLUEPRINT_COMMANDS = {"create", "delete"}


class ReadinessCheck(TypedDict):
    detail: str
    name: str
    result: Literal["pass", "fail"]


class Readiness(TypedDict):
    status: Literal["pass", "fail"]
    checks: list[ReadinessCheck]


def authorize_blueprint(command: str, scope: str, role: str | None, rules_file: Path | None) -> None:
    if command not in PROTECTED_BLUEPRINT_COMMANDS:
        return

    operation = f"blueprint:{command}"
    if scope == "system":
        raise ForgeError("forbidden", f"System scope is unsupported for {operation}")
    if rules_file is None:
        return

    rules = read_yaml_mapping(rules_file)
    if operation not in rules:
        return

    required_role = rules[operation]
    if not isinstance(required_role, str):
        raise ForgeError("configuration_error", f"The role for {operation} must be a string")
    if role != required_role:
        raise ForgeError("forbidden", f"{operation} requires role {required_role!r}")


def rules_file_format(path: Path | None) -> tuple[Literal["pass", "fail"], str]:
    if path is None:
        return "pass", "No rules file configured"
    if not path.is_file():
        return "fail", f"Rules file does not exist or is not a file: {path}"

    extension = path.suffix.lower()
    if extension in (".yaml", ".yml"):
        return "pass", "Rules file has a YAML extension"
    if extension == ".json":
        return "fail", "Rules file has a JSON extension"

    try:
        with path.open(encoding="utf-8") as source:
            first_content = next((line.lstrip() for line in source if line.strip()), "")
    except (OSError, UnicodeError) as error:
        return "fail", f"Cannot inspect rules file: {error}"
    if first_content.startswith("{"):
        return "fail", "Rules file content appears to be JSON"
    return "fail", "Rules file must have a .yaml or .yml extension"


def check_readiness(rules_file: Path | None) -> Readiness:
    result, detail = rules_file_format(rules_file)
    checks: list[ReadinessCheck] = [
        {"detail": detail, "name": "rules_file_format", "result": result}
    ]
    return {
        "status": "pass" if all(check["result"] == "pass" for check in checks) else "fail",
        "checks": checks,
    }
