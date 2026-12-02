"""Report readiness checks without loading policy rules or opening the store."""

from pathlib import Path


def _rules_file_format(path: Path | None) -> tuple[str, str]:
    if path is None:
        return "pass", "No rules file is configured"
    if not path.is_file():
        return "fail", f"Rules file does not exist: {path}"

    match path.suffix.lower():
        case ".yaml" | ".yml":
            return "pass", f"Rules file has a YAML extension: {path}"
        case ".json":
            return "fail", f"Rules file must be YAML; found JSON: {path}"

    try:
        with path.open(encoding="utf-8") as source:
            first_line = next((line.lstrip() for line in source if line.strip()), "")
    except (OSError, ValueError) as exc:
        return "fail", f"Could not inspect rules file {path}: {exc}"
    if first_line.startswith("{"):
        return "fail", f"Rules file must be YAML; found JSON: {path}"
    return "fail", f"Rules file must have a .yaml or .yml extension: {path}"


def check_readiness(rules_file: Path | None) -> dict:
    result, detail = _rules_file_format(rules_file)
    checks = [{"name": "rules_file_format", "result": result, "detail": detail}]
    status = "pass" if all(check["result"] == "pass" for check in checks) else "fail"
    return {"status": status, "checks": checks}
