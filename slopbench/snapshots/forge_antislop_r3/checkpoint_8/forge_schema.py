"""Manage the explicit schema version of an existing or new Forge database."""

import sqlite3
from contextlib import closing
from pathlib import Path

from forge_allocations import ALLOCATION_SCHEMA, ensure_tenant_column
from forge_errors import ForgeError
from forge_modules import MODULE_SCHEMA
from forge_store import BLUEPRINT_SCHEMA, DATABASE_NAME, open_database
from forge_tags import TAG_SCHEMA
from forge_units import UNIT_SCHEMA


SCHEMA_HEAD = 1
RESOURCE_SCHEMAS = (BLUEPRINT_SCHEMA, UNIT_SCHEMA, MODULE_SCHEMA, TAG_SCHEMA, ALLOCATION_SCHEMA)


def stored_version(connection: sqlite3.Connection) -> int | None:
    if connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'forge_schema'"
    ).fetchone() is None:
        return None
    row = connection.execute("SELECT version FROM forge_schema WHERE id = 1").fetchone()
    return row[0] if row is not None else None


def apply_schema(connection: sqlite3.Connection) -> None:
    for statement in RESOURCE_SCHEMAS:
        connection.execute(statement)
    ensure_tenant_column(connection)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS forge_schema (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            version INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        """
        INSERT INTO forge_schema (id, version) VALUES (1, ?)
        ON CONFLICT (id) DO UPDATE SET version = excluded.version
        """,
        (SCHEMA_HEAD,),
    )


def execute_schema(command: str, data_dir: Path) -> dict[str, str]:
    if command != "init" and not (data_dir / DATABASE_NAME).is_file():
        raise ForgeError("not_found", "Schema has not been initialized")

    with closing(open_database(data_dir)) as connection, connection:
        # Keep version inspection and schema changes in the same transaction.
        connection.execute("BEGIN" if command == "version" else "BEGIN IMMEDIATE")
        version = stored_version(connection)
        if command == "init":
            if version is not None:
                raise ForgeError("conflict", "Schema has already been initialized")
            apply_schema(connection)
            return {"status": "created"}
        if version is None:
            raise ForgeError("not_found", "Schema has not been initialized")
        if command == "version":
            return {"version": str(version)}
        if version == SCHEMA_HEAD:
            return {"status": "up_to_date", "version": str(version)}
        if version > SCHEMA_HEAD:
            raise ForgeError("validation_error", f"Unsupported schema version: {version}")
        apply_schema(connection)
        return {"status": "upgraded", "version": str(SCHEMA_HEAD)}
