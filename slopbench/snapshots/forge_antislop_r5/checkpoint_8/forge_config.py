"""YAML configuration loading and startup plugin registration checks."""

from pathlib import Path

import yaml

from forge_input import ForgeError


def read_yaml_mapping(path: Path, label: str) -> dict[object, object]:
    try:
        with path.open("rb") as source:
            document = yaml.safe_load(source)
    except (OSError, ValueError, yaml.YAMLError, RecursionError) as error:
        raise ForgeError("configuration_error", f"Unable to load {label} {path} ({error})") from error
    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ForgeError("configuration_error", f"{label.capitalize()} must be a YAML mapping")
    return document


def load_configuration(path: Path, data_dir: Path | None) -> Path | None:
    """Validate startup configuration and return its optional rules path."""
    config = read_yaml_mapping(path, "configuration")
    rules_file = None
    if "rules_file" in config:
        value = config["rules_file"]
        if not isinstance(value, str) or not value:
            raise ForgeError("configuration_error", "rules_file must be a non-empty string path")
        rules_file = path.parent / value

    enabled = config.get("enabled_plugins", [])
    if not isinstance(enabled, list) or not all(isinstance(name, str) for name in enabled):
        raise ForgeError("configuration_error", "enabled_plugins must be a list of strings")
    for name in enabled:
        if (
            data_dir is None or not name or name == ".." or Path(name).name != name
            or not (data_dir / "plugins" / name).is_dir()
        ):
            raise ForgeError("configuration_error", f"Plugin {name!r} is not registered")
    return rules_file
