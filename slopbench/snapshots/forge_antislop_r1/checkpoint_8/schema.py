"""Initialize, inspect, and upgrade the SQLite schema."""

import sqlite3
from contextlib import closing
from pathlib import Path

import allocations
import modules
import storage
import tags
import units
from blueprints import ForgeError

HEAD = 1


def current_version(connection: sqlite3.Connection) -> int:
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone():
        return connection.execute("SELECT version FROM schema_version").fetchone()[0]
    raise ForgeError("not_found", "Schema has not been initialized")


def apply_head(connection: sqlite3.Connection) -> None:
    for initialize in (
        storage.initialize, allocations.initialize, units.initialize, modules.initialize,
        tags.initialize,
    ):
        initialize(connection)


def run(command: str, data_dir: Path) -> dict[str, str]:
    if command != "init" and not storage.database_path(data_dir).is_file():
        raise ForgeError("not_found", "Schema has not been initialized")

    with closing(storage.connect(data_dir)) as connection, connection:
        if command != "version":
            connection.execute("BEGIN IMMEDIATE")
        if command == "init":
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_version (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    version INTEGER NOT NULL
                )
                """
            )
            inserted = connection.execute(
                "INSERT INTO schema_version VALUES (1, ?) ON CONFLICT(id) DO NOTHING", (HEAD,)
            )
            if not inserted.rowcount:
                raise ForgeError("conflict", "Schema already exists")
            apply_head(connection)
            return {"status": "created"}

        version = current_version(connection)
        if command == "version":
            return {"version": str(version)}
        if version >= HEAD:
            return {"status": "up_to_date", "version": str(version)}
        apply_head(connection)
        connection.execute("UPDATE schema_version SET version = ?", (HEAD,))
        return {"status": "upgraded", "version": str(HEAD)}
