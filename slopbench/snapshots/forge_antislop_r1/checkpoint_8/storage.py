"""SQLite persistence for blueprints. The caller manages transactions."""

import json
import sqlite3
from pathlib import Path
from typing import Any

from blueprints import ForgeError


def connect(data_dir: Path) -> sqlite3.Connection:
    data_dir.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(database_path(data_dir), timeout=30)


def database_path(data_dir: Path) -> Path:
    return data_dir / "forge.sqlite3"


def initialize(connection: sqlite3.Connection) -> None:
    # UTF-8 byte keys sort lexicographically and preserve escaped surrogates.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS blueprints (
            uuid BLOB PRIMARY KEY NOT NULL,
            name BLOB UNIQUE NOT NULL,
            created_at TEXT NOT NULL,
            document TEXT NOT NULL
        )
        """
    )


def create(connection: sqlite3.Connection, blueprint: dict[str, Any]) -> dict[str, Any]:
    name = blueprint["name"]
    cursor = connection.execute(
        """
        INSERT INTO blueprints (uuid, name, created_at, document)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(name) DO NOTHING
        """,
        (
            blueprint["uuid"].encode("ascii"),
            name.encode("utf-8", "surrogatepass"),
            blueprint["created_at"],
            json.dumps(blueprint),
        ),
    )
    if not cursor.rowcount:
        raise ForgeError("conflict", f"Blueprint named {name!r} already exists")
    return blueprint


def list_all(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT document FROM blueprints ORDER BY created_at, name, uuid"
    )
    return [json.loads(document) for (document,) in rows]


def get(connection: sqlite3.Connection, identifier: str) -> dict[str, Any]:
    row = connection.execute(
        "SELECT document FROM blueprints WHERE uuid = ?",
        (identifier.encode("utf-8", "surrogatepass"),),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No blueprint has UUID {identifier!r}")
    return json.loads(row[0])


def get_by_name(connection: sqlite3.Connection, name: str) -> dict[str, Any]:
    row = connection.execute(
        "SELECT document FROM blueprints WHERE name = ?",
        (name.encode("utf-8", "surrogatepass"),),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No blueprint named {name!r} exists")
    return json.loads(row[0])


def delete(connection: sqlite3.Connection, identifier: str) -> dict[str, int]:
    cursor = connection.execute(
        "DELETE FROM blueprints WHERE uuid = ?",
        (identifier.encode("utf-8", "surrogatepass"),),
    )
    if not cursor.rowcount:
        raise ForgeError("not_found", f"No blueprint has UUID {identifier!r}")
    return {"deleted": cursor.rowcount}


def delete_names(connection: sqlite3.Connection, names: list[str]) -> dict[str, int]:
    """Raise on unresolved names so the caller rolls back the entire batch."""
    missing: list[str] = []
    deleted = 0
    for name in dict.fromkeys(names):
        cursor = connection.execute(
            "DELETE FROM blueprints WHERE name = ?",
            (name.encode("utf-8", "surrogatepass"),),
        )
        if cursor.rowcount:
            deleted += cursor.rowcount
        else:
            missing.append(name)

    if missing:
        raise ForgeError(
            "not_found",
            f"No blueprints match these names {json.dumps(missing, ensure_ascii=False)}",
        )
    return {"deleted": deleted}
