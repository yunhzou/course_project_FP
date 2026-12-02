"""Load YAML configuration and validate startup settings."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from forge_errors import ForgeError


@dataclass(frozen=True)
class Configuration:
    rules_file: Path | None = None
    enabled_plugins: tuple[str, ...] = ()


def read_yaml_mapping(path: Path) -> dict[Any, Any]:
    """Read a YAML mapping, treating an empty document as an empty mapping."""
    try:
        with path.open(encoding="utf-8") as source:
            document = yaml.safe_load(source)
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise ForgeError("configuration_error", f"Cannot load {path}: {error}") from error
    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ForgeError("configuration_error", f"{path} must contain a YAML mapping")
    return document


def load_configuration(path: Path | None) -> Configuration:
    if path is None:
        return Configuration()

    document = read_yaml_mapping(path)
    rules_file = document.get("rules_file")
    if "rules_file" in document and (not isinstance(rules_file, str) or not rules_file):
        raise ForgeError("configuration_error", "rules_file must be a non-empty string path")

    plugins = document.get("enabled_plugins", [])
    if not isinstance(plugins, list) or any(not isinstance(name, str) for name in plugins):
        raise ForgeError("configuration_error", "enabled_plugins must be a list of strings")
    return Configuration(Path(rules_file) if rules_file is not None else None, tuple(plugins))


def validate_plugins(plugins: tuple[str, ...], data_dir: Path | None) -> None:
    try:
        for name in plugins:
            if (
                data_dir is None
                or name in ("", "..")
                or Path(name).name != name
                or not (data_dir / "plugins" / name).is_dir()
            ):
                raise ForgeError("configuration_error", f"Unregistered plugin: {name!r}")
    except OSError as error:
        raise ForgeError("configuration_error", f"Cannot inspect the plugin registry: {error}") from error
