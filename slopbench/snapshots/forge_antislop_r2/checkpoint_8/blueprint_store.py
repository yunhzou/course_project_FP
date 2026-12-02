"""SQLite persistence for blueprints and atomic batch deletion."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from blueprints import Blueprint, BlueprintInput
from forge_input import ForgeError


DATABASE_NAME = "blueprints.sqlite3"


def open_database(data_dir: Path) -> sqlite3.Connection:
    """Open the database, creating its parent directory when needed."""
    data_dir.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(data_dir / DATABASE_NAME)


class BlueprintStore:
    """Store JSON blueprints with an index for each unique identifier."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS blueprints (
                uuid TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                document TEXT NOT NULL
            )
            """
        )

    def create(self, data: BlueprintInput) -> Blueprint:
        blueprint = Blueprint(
            **data,
            uuid=str(uuid4()),
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        with self.connection:
            # Encode names as JSON so the index accepts every JSON string.
            inserted = self.connection.execute(
                """
                INSERT INTO blueprints (uuid, name, document) VALUES (?, ?, ?)
                ON CONFLICT(name) DO NOTHING
                """,
                (blueprint["uuid"], json.dumps(data["name"]), json.dumps(blueprint)),
            ).rowcount
            if not inserted:
                raise ForgeError(
                    "conflict", f"Blueprint name already exists: {data['name']!r}"
                )
        return blueprint

    def list_all(self) -> list[Blueprint]:
        blueprints = [
            json.loads(document)
            for (document,) in self.connection.execute("SELECT document FROM blueprints")
        ]
        return sorted(
            blueprints, key=lambda item: (item["created_at"], item["name"], item["uuid"])
        )

    def get(self, uuid: str) -> Blueprint:
        row = self.connection.execute(
            "SELECT document FROM blueprints WHERE uuid = ?", (uuid,)
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Blueprint UUID not found: {uuid!r}")
        return json.loads(row[0])

    def get_by_name(self, name: str) -> Blueprint:
        row = self.connection.execute(
            "SELECT document FROM blueprints WHERE name = ?", (json.dumps(name),)
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Blueprint name not found: {name!r}")
        return json.loads(row[0])

    def delete(self, uuid: str) -> int:
        with self.connection:
            count = self.connection.execute(
                "DELETE FROM blueprints WHERE uuid = ?", (uuid,)
            ).rowcount
            if not count:
                raise ForgeError("not_found", f"Blueprint UUID not found: {uuid!r}")
        return count

    def delete_names(self, names: list[str]) -> int:
        encoded_names = {name: json.dumps(name) for name in names}
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            missing = [
                name
                for name, encoded in encoded_names.items()
                if self.connection.execute(
                    "SELECT 1 FROM blueprints WHERE name = ?", (encoded,)
                ).fetchone() is None
            ]
            if missing:
                raise ForgeError("not_found", f"Blueprint names not found: {missing!r}")
            return self.connection.executemany(
                "DELETE FROM blueprints WHERE name = ?",
                ((encoded,) for encoded in encoded_names.values()),
            ).rowcount
