"""SQLite table definitions and explicit Forge schema lifecycle operations."""

import sqlite3
from contextlib import closing
from pathlib import Path

from forge_input import ForgeError


SCHEMA_HEAD = 1
DATABASE_FILENAME = "forge.sqlite3"


def init_schema(data_dir: Path) -> dict[str, str]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data_dir / DATABASE_FILENAME)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS schema_version (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                version INTEGER NOT NULL
            )
        """)
        inserted = connection.execute(
            "INSERT INTO schema_version VALUES (1, ?) ON CONFLICT(id) DO NOTHING", (SCHEMA_HEAD,)
        )
        if not inserted.rowcount:
            raise ForgeError("conflict", "The schema has already been initialized")
        _apply_schema(connection)
    return {"status": "created"}


def schema_version(data_dir: Path) -> dict[str, str]:
    with closing(_open_existing_database(data_dir, "ro")) as connection:
        return {"version": str(_read_version(connection))}


def upgrade_schema(data_dir: Path) -> dict[str, str]:
    with closing(_open_existing_database(data_dir, "rw")) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        version = _read_version(connection)
        if version >= SCHEMA_HEAD:
            return {"status": "up_to_date", "version": str(version)}
        _apply_schema(connection)
        connection.execute("UPDATE schema_version SET version = ? WHERE id = 1", (SCHEMA_HEAD,))
    return {"status": "upgraded", "version": str(SCHEMA_HEAD)}


def _open_existing_database(data_dir: Path, mode: str) -> sqlite3.Connection:
    path = data_dir / DATABASE_FILENAME
    if not path.exists():
        raise ForgeError("not_found", "The schema has not been initialized")
    return sqlite3.connect(f"{path.absolute().as_uri()}?mode={mode}", uri=True)


def _read_version(connection: sqlite3.Connection) -> int:
    if connection.execute("""
        SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'schema_version'
    """).fetchone():
        row = connection.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
        if row is not None:
            return row[0]
    raise ForgeError("not_found", "The schema has not been initialized")


def _apply_schema(connection: sqlite3.Connection) -> None:
    ensure_blueprints(connection)
    ensure_allocations(connection)
    ensure_units(connection)
    ensure_modules(connection)
    ensure_tags(connection)


def ensure_blueprints(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS blueprints (
            uuid TEXT PRIMARY KEY,
            name BLOB NOT NULL UNIQUE,
            requirement_sets TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)


def ensure_allocations(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS allocations (
            uuid TEXT PRIMARY KEY,
            blueprint_name BLOB NOT NULL,
            requirement_set_index INTEGER NOT NULL,
            binding_status TEXT NOT NULL,
            assignment_id TEXT,
            created_at TEXT NOT NULL,
            tenant_id BLOB
        )
    """)
    columns = connection.execute("PRAGMA table_info(allocations)")
    if not any(column[1] == "tenant_id" for column in columns):
        connection.execute("ALTER TABLE allocations ADD COLUMN tenant_id BLOB")


def ensure_units(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS units (
            uuid TEXT PRIMARY KEY,
            category BLOB NOT NULL,
            manufacturer BLOB NOT NULL,
            host BLOB NOT NULL,
            status TEXT NOT NULL,
            parent_uuid TEXT REFERENCES units(uuid),
            module_uuids TEXT NOT NULL,
            capacity TEXT NOT NULL,
            created_at TEXT NOT NULL,
            capabilities TEXT NOT NULL DEFAULT '[]'
        )
    """)
    columns = connection.execute("PRAGMA table_info(units)")
    if not any(column[1] == "capabilities" for column in columns):
        connection.execute("""
            ALTER TABLE units ADD COLUMN capabilities TEXT NOT NULL DEFAULT '[]'
        """)


def ensure_modules(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS modules (
            uuid TEXT PRIMARY KEY,
            unit_uuid TEXT NOT NULL REFERENCES units(uuid),
            component_type BLOB NOT NULL,
            firmware_image TEXT,
            created_at TEXT NOT NULL
        )
    """)


def ensure_tags(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS tags (
            uuid TEXT PRIMARY KEY,
            module_uuid TEXT NOT NULL REFERENCES modules(uuid),
            key BLOB NOT NULL,
            value BLOB NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (module_uuid, key)
        )
    """)
