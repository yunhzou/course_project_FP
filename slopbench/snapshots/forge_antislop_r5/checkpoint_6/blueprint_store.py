"""SQLite persistence for Forge blueprints."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from blueprint import Blueprint
from forge_input import ForgeError


@contextmanager
def open_store(data_dir: Path) -> Iterator["BlueprintStore"]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data_dir / "forge.sqlite3")) as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS blueprints (
                uuid TEXT PRIMARY KEY,
                name BLOB NOT NULL UNIQUE,
                requirement_sets TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        connection.row_factory = sqlite3.Row
        yield BlueprintStore(connection)


def decode_blueprint(row: sqlite3.Row) -> Blueprint:
    return Blueprint(
        uuid=row["uuid"],
        name=row["name"].decode("utf-8", errors="surrogatepass"),
        requirement_sets=json.loads(row["requirement_sets"]),
        created_at=row["created_at"],
    )


class BlueprintStore:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    def create(self, name: str, requirement_sets: list[dict[str, object]]) -> Blueprint:
        blueprint = Blueprint(
            uuid=str(uuid4()),
            name=name,
            requirement_sets=requirement_sets,
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        # UTF-8 bytes preserve lexicographic order and round-trip escaped surrogates.
        with self.connection:
            inserted = self.connection.execute("""
                INSERT INTO blueprints (uuid, name, requirement_sets, created_at)
                VALUES (?, ?, ?, ?) ON CONFLICT(name) DO NOTHING
            """, (
                blueprint["uuid"],
                name.encode("utf-8", errors="surrogatepass"),
                json.dumps(requirement_sets),
                blueprint["created_at"],
            ))
            if inserted.rowcount == 0:
                raise ForgeError("conflict", f"A blueprint named {name!r} already exists")
        return blueprint

    def list_blueprints(self) -> list[Blueprint]:
        rows = self.connection.execute(
            "SELECT * FROM blueprints ORDER BY created_at, name, uuid"
        )
        return [decode_blueprint(row) for row in rows]

    def get(self, uuid: str) -> Blueprint:
        row = self.connection.execute(
            "SELECT * FROM blueprints WHERE uuid = ?", (uuid,)
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"No blueprint matches identifier {uuid!r}")
        return decode_blueprint(row)

    def get_by_name(self, name: str) -> Blueprint:
        row = self.connection.execute(
            "SELECT * FROM blueprints WHERE name = ?",
            (name.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"No blueprint matches name {name!r}")
        return decode_blueprint(row)

    def delete(self, uuid: str) -> None:
        with self.connection:
            deleted = self.connection.execute(
                "DELETE FROM blueprints WHERE uuid = ?", (uuid,)
            )
            if deleted.rowcount == 0:
                raise ForgeError("not_found", f"No blueprint matches identifier {uuid!r}")

    def delete_names(self, names: list[str]) -> int:
        # Hold the write lock from the first deletion through commit or rollback.
        with self.connection:
            deleted = {}
            for name in dict.fromkeys(names):
                cursor = self.connection.execute(
                    "DELETE FROM blueprints WHERE name = ?",
                    (name.encode("utf-8", errors="surrogatepass"),),
                )
                deleted[name] = cursor.rowcount

            unresolved = [repr(name) for name in names if not deleted[name]]
            if unresolved:
                raise ForgeError("not_found", f"No blueprints match these names {', '.join(unresolved)}")
        return len(deleted)
