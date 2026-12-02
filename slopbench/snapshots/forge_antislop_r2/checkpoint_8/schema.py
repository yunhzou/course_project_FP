"""Manage the version of the SQLite schema used by Forge resource stores."""

import sqlite3
from contextlib import closing
from pathlib import Path

from allocation_store import AllocationStore
from blueprint_store import DATABASE_NAME, BlueprintStore, open_database
from forge_input import ForgeError
from module_store import ModuleStore
from tag_store import TagStore
from unit_store import UnitStore


SCHEMA_HEAD = 1


def stored_version(connection: sqlite3.Connection) -> int | None:
    metadata = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'forge_schema'"
    ).fetchone()
    if metadata is None:
        return None
    row = connection.execute("SELECT version FROM forge_schema WHERE id = 1").fetchone()
    return row[0] if row is not None else None


def create_resource_tables(connection: sqlite3.Connection) -> None:
    for store in (BlueprintStore, AllocationStore, UnitStore, ModuleStore, TagStore):
        store(connection)


def run_schema(command: str, data_dir: Path) -> dict[str, str]:
    if command != "init" and not (data_dir / DATABASE_NAME).is_file():
        raise ForgeError("not_found", "Schema has not been initialized")

    with closing(open_database(data_dir)) as connection, connection:
        connection.execute("BEGIN" if command == "version" else "BEGIN IMMEDIATE")
        version = stored_version(connection)

        if command == "init":
            if version is not None:
                raise ForgeError("conflict", "Schema already exists")
            create_resource_tables(connection)
            connection.execute(
                "CREATE TABLE IF NOT EXISTS forge_schema ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL)"
            )
            connection.execute("INSERT INTO forge_schema VALUES (1, ?)", (SCHEMA_HEAD,))
            return {"status": "created"}

        if version is None:
            raise ForgeError("not_found", "Schema has not been initialized")
        if command == "version":
            return {"version": str(version)}
        if version >= SCHEMA_HEAD:
            return {"status": "up_to_date", "version": str(version)}

        create_resource_tables(connection)
        connection.execute("UPDATE forge_schema SET version = ? WHERE id = 1", (SCHEMA_HEAD,))
        return {"status": "upgraded", "version": str(SCHEMA_HEAD)}
