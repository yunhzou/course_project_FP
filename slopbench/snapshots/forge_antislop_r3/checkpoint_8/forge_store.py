"""SQLite persistence for Forge blueprints."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from forge_errors import ForgeError


DATABASE_NAME = "forge.sqlite3"

BLUEPRINT_SCHEMA = """
CREATE TABLE IF NOT EXISTS blueprints (
    uuid TEXT PRIMARY KEY,
    name BLOB NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    blueprint TEXT NOT NULL
)
"""


def open_database(data_dir: Path) -> sqlite3.Connection:
    data_dir.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(data_dir / DATABASE_NAME)


def name_key(name: str) -> bytes:
    """Encode names for lexicographic ordering, including lone surrogates."""
    return name.encode("utf-8", errors="surrogatepass")


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class BlueprintStore:
    """Read and mutate blueprints through an open SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        connection.execute(BLUEPRINT_SCHEMA)

    def create(self, definition: dict[str, Any]) -> dict[str, Any]:
        blueprint = {
            "uuid": str(uuid4()),
            **definition,
            "created_at": utc_timestamp(),
        }
        name = blueprint["name"]
        with self.connection:
            inserted = self.connection.execute(
                """
                INSERT INTO blueprints (uuid, name, created_at, blueprint)
                VALUES (?, ?, ?, ?) ON CONFLICT (name) DO NOTHING
                """,
                (
                    blueprint["uuid"],
                    name_key(name),
                    blueprint["created_at"],
                    json.dumps(blueprint),
                ),
            )
            if inserted.rowcount == 0:
                raise ForgeError("conflict", f"Blueprint name already exists: {name}")
        return blueprint

    def list_all(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT blueprint FROM blueprints ORDER BY created_at, name, uuid"
        )
        return [json.loads(blueprint) for (blueprint,) in rows]

    def get(self, identifier: str) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT blueprint FROM blueprints WHERE uuid = CAST(? AS TEXT)",
            (identifier.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Blueprint not found: {identifier}")
        return json.loads(row[0])

    def get_by_name(self, name: str) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT blueprint FROM blueprints WHERE name = ?", (name_key(name),)
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Blueprint not found: {name}")
        return json.loads(row[0])

    def delete(self, identifier: str) -> int:
        with self.connection:
            deleted = self.connection.execute(
                "DELETE FROM blueprints WHERE uuid = CAST(? AS TEXT)",
                (identifier.encode("utf-8", errors="surrogatepass"),),
            ).rowcount
            if not deleted:
                raise ForgeError("not_found", f"Blueprint not found: {identifier}")
        return deleted

    def delete_names(self, names: list[str]) -> int:
        """Delete all resolved names in one transaction, or roll back."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            deleted = 0
            missing = []
            for name in dict.fromkeys(names):
                count = self.connection.execute(
                    "DELETE FROM blueprints WHERE name = ?", (name_key(name),)
                ).rowcount
                if count:
                    deleted += count
                else:
                    missing.append(name)
            if missing:
                detail = json.dumps(missing, ensure_ascii=False)
                raise ForgeError("not_found", f"Blueprint names not found: {detail}")
        return deleted
