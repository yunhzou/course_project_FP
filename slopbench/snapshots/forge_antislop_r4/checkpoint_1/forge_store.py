"""Persist blueprints and run operations against the local SQLite database."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from forge_errors import ForgeError


def _blueprint(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "uuid": row["uuid"],
        "name": row["name"].decode("utf-8", errors="surrogatepass"),
        "requirement_sets": json.loads(row["requirement_sets"]),
        "created_at": row["created_at"],
    }


class BlueprintStore:
    """Open a database connection per operation and commit successful writes."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.data_dir / "forge.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""
                CREATE TABLE IF NOT EXISTS blueprints (
                    uuid TEXT NOT NULL PRIMARY KEY,
                    name BLOB NOT NULL UNIQUE,
                    requirement_sets TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """)
            yield db

    def create(self, name: str, requirement_sets: list[dict[str, Any]]) -> dict[str, Any]:
        blueprint = {
            "uuid": str(uuid4()),
            "name": name,
            "requirement_sets": requirement_sets,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        # UTF-8 bytes sort by code point and preserve escaped surrogates in JSON names.
        with self._connect() as db:
            inserted = db.execute(
                """
                INSERT INTO blueprints (uuid, name, requirement_sets, created_at)
                VALUES (?, ?, ?, ?) ON CONFLICT(name) DO NOTHING
                """,
                (
                    blueprint["uuid"],
                    name.encode("utf-8", errors="surrogatepass"),
                    json.dumps(requirement_sets),
                    blueprint["created_at"],
                ),
            )
            if inserted.rowcount == 0:
                raise ForgeError(
                    "conflict", f"Blueprint name already exists: {json.dumps(name, ensure_ascii=False)}"
                )
        return blueprint

    def list_blueprints(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM blueprints ORDER BY created_at, name, uuid")
            return [_blueprint(row) for row in rows]

    def get(self, identifier: str) -> dict[str, Any]:
        with self._connect() as db:
            row = db.execute("SELECT * FROM blueprints WHERE uuid = ?", (identifier,)).fetchone()
            if row is None:
                raise ForgeError("not_found", f"Blueprint not found: {identifier}")
            return _blueprint(row)

    def delete(self, identifier: str) -> int:
        with self._connect() as db:
            deleted = db.execute("DELETE FROM blueprints WHERE uuid = ?", (identifier,))
            if deleted.rowcount == 0:
                raise ForgeError("not_found", f"Blueprint not found: {identifier}")
            return deleted.rowcount

    def delete_names(self, names: list[str]) -> int:
        with self._connect() as db:
            # Reserve the write lock before resolving any names.
            db.execute("BEGIN IMMEDIATE")
            keys = [(name.encode("utf-8", errors="surrogatepass"),) for name in names]
            missing = [
                name
                for name, key in zip(names, keys)
                if db.execute("SELECT 1 FROM blueprints WHERE name = ?", key).fetchone() is None
            ]
            if missing:
                raise ForgeError(
                    "not_found", f"Blueprint names not found: {json.dumps(missing, ensure_ascii=False)}"
                )
            return db.executemany("DELETE FROM blueprints WHERE name = ?", keys).rowcount
