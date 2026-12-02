"""Load startup configuration and evaluate blueprint access rules."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from forge_errors import ForgeError


@dataclass(frozen=True)
class Config:
    rules_file: Path | None = None
    enabled_plugins: tuple[str, ...] = ()


def _read_mapping(path: Path) -> dict[Any, Any]:
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ForgeError("configuration_error", f"Could not read {path}: {exc}") from exc
    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ForgeError("configuration_error", f"Expected a YAML mapping in {path}")
    return document


def load_config(path: Path | None) -> Config:
    if path is None:
        return Config()

    document = _read_mapping(path)
    rules_file = document.get("rules_file")
    if "rules_file" in document and (not isinstance(rules_file, str) or not rules_file):
        raise ForgeError("configuration_error", "rules_file must be a non-empty string path")

    plugins = document.get("enabled_plugins", [])
    if not isinstance(plugins, list) or any(not isinstance(name, str) for name in plugins):
        raise ForgeError("configuration_error", "enabled_plugins must be a list of strings")
    return Config(Path(rules_file) if rules_file is not None else None, tuple(plugins))


def validate_plugins(names: tuple[str, ...], data_dir: Path | None) -> None:
    for name in names:
        if (
            data_dir is None
            or name == ".."
            or Path(name).name != name
            or not (data_dir / "plugins" / name).is_dir()
        ):
            raise ForgeError("configuration_error", f"Unregistered plugin: {name!r}")


def authorize_blueprint(operation: str, scope: str, role: str | None, rules_file: Path | None) -> None:
    if scope == "system":
        raise ForgeError("forbidden", f"System scope is unsupported for {operation}")
    if rules_file is None:
        return

    rules = _read_mapping(rules_file)
    if operation not in rules:
        return
    required_role = rules[operation]
    if not isinstance(required_role, str):
        raise ForgeError("configuration_error", f"The rule for {operation} must specify a role string")
    if role != required_role:
        raise ForgeError("forbidden", f"{operation} requires role {required_role!r}")
