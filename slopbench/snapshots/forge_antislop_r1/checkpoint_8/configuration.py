"""Load and validate Forge's startup configuration."""

from pathlib import Path
from typing import Any

import yaml

from blueprints import ForgeError


def load_yaml_mapping(path: Path) -> dict[Any, Any]:
    try:
        contents = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise ForgeError("configuration_error", f"Could not load {path}: {error}") from error

    if contents is None:
        return {}
    if not isinstance(contents, dict):
        raise ForgeError("configuration_error", f"{path} must contain a YAML mapping")
    return contents


def load(config_file: Path | None, data_dir: Path | None) -> Path | None:
    """Validate startup settings and resolve a rules path relative to its config file."""
    if config_file is None:
        return None

    config = load_yaml_mapping(config_file)
    rules_file = None
    if "rules_file" in config:
        value = config["rules_file"]
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ForgeError("configuration_error", "rules_file must be a non-empty string path")
        rules_file = config_file.parent / value

    enabled_plugins = config.get("enabled_plugins", [])
    if not isinstance(enabled_plugins, list) or any(
        not isinstance(name, str) for name in enabled_plugins
    ):
        raise ForgeError("configuration_error", "enabled_plugins must be a list of strings")

    for name in enabled_plugins:
        if (
            data_dir is None
            or not name
            or Path(name).name != name
            or name == ".."
            or not (data_dir / "plugins" / name).is_dir()
        ):
            raise ForgeError("configuration_error", f"Plugin {name!r} is not registered")

    return rules_file
