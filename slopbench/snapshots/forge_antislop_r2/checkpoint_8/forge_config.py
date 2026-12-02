"""Load Forge configuration and validate startup plugin registration."""

from dataclasses import dataclass
from pathlib import Path

import yaml

from forge_input import ForgeError


@dataclass(frozen=True)
class Configuration:
    rules_file: Path | None = None
    enabled_plugins: tuple[str, ...] = ()


def read_yaml_mapping(path: Path) -> dict[object, object]:
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise ForgeError("configuration_error", f"Cannot read YAML from {path}: {error}") from error
    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ForgeError("configuration_error", f"Expected a YAML mapping in {path}")
    return document


def load_configuration(path: Path | None) -> Configuration:
    if path is None:
        return Configuration()

    document = read_yaml_mapping(path)
    rules_file = document.get("rules_file")
    if "rules_file" in document and (not isinstance(rules_file, str) or not rules_file.strip()):
        raise ForgeError("configuration_error", "rules_file must be a non-empty string path")

    plugins = document.get("enabled_plugins", [])
    if not isinstance(plugins, list) or not all(isinstance(name, str) for name in plugins):
        raise ForgeError("configuration_error", "enabled_plugins must be a list of strings")

    return Configuration(Path(rules_file) if isinstance(rules_file, str) else None, tuple(plugins))


def validate_plugins(names: tuple[str, ...], data_dir: Path | None) -> None:
    if data_dir is None:
        raise ForgeError("configuration_error", "--data-dir is required to validate enabled_plugins")
    plugins_dir = data_dir / "plugins"
    for name in names:
        if name != Path(name).name or name in ("", "..") or not (plugins_dir / name).is_dir():
            raise ForgeError("configuration_error", f"Unregistered plugin: {name!r}")
