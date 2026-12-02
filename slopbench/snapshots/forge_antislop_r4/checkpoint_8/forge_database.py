"""Manage SQLite connections and the explicitly initialized schema version."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from forge_errors import ForgeError

DATABASE_NAME = "forge.sqlite3"
SCHEMA_HEAD = 1


@contextmanager
def connect(data_dir: Path) -> Iterator[sqlite3.Connection]:
    """Open the store and retain lazy table creation for existing commands."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data_dir / DATABASE_NAME)) as db, db:
        db.row_factory = sqlite3.Row
        _ensure_tables(db)
        yield db


def _ensure_tables(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS blueprints (
            uuid TEXT NOT NULL PRIMARY KEY,
            name BLOB NOT NULL UNIQUE,
            requirement_sets TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS allocations (
            uuid TEXT NOT NULL PRIMARY KEY,
            blueprint_name BLOB NOT NULL,
            requirement_set_index INTEGER NOT NULL,
            binding_status TEXT NOT NULL,
            assignment_id TEXT,
            created_at TEXT NOT NULL,
            tenant_id BLOB
        )
        """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS units (
            uuid BLOB NOT NULL PRIMARY KEY,
            category BLOB NOT NULL,
            manufacturer BLOB NOT NULL,
            host BLOB NOT NULL,
            status TEXT NOT NULL,
            parent_uuid BLOB,
            module_uuids TEXT NOT NULL,
            capacity TEXT NOT NULL,
            created_at TEXT NOT NULL,
            capabilities TEXT NOT NULL DEFAULT '[]'
        )
        """)
    _add_column(db, "allocations", "tenant_id", "BLOB")
    _add_column(db, "units", "capabilities", "TEXT NOT NULL DEFAULT '[]'")
    db.execute("""
        CREATE TABLE IF NOT EXISTS modules (
            uuid BLOB NOT NULL PRIMARY KEY,
            unit_uuid BLOB NOT NULL REFERENCES units(uuid),
            component_type BLOB NOT NULL,
            firmware_image TEXT,
            created_at TEXT NOT NULL
        )
        """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS tags (
            uuid BLOB NOT NULL PRIMARY KEY,
            module_uuid BLOB NOT NULL REFERENCES modules(uuid),
            key BLOB NOT NULL,
            value BLOB NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (module_uuid, key)
        )
        """)


def _add_column(db: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    """Add a column to an older database, checking again after acquiring the write lock."""
    column_exists = "SELECT 1 FROM pragma_table_info(?) WHERE name = ?"
    if db.execute(column_exists, (table, column)).fetchone() is not None:
        return
    if db.in_transaction:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(column_exists, (table, column)).fetchone() is None:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def initialize_schema(data_dir: Path) -> dict[str, str]:
    """Create the head schema and record initialization in one transaction."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data_dir / DATABASE_NAME)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS forge_schema (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                version INTEGER NOT NULL
            )
            """)
        inserted = db.execute(
            "INSERT INTO forge_schema VALUES (1, ?) ON CONFLICT(singleton) DO NOTHING",
            (SCHEMA_HEAD,),
        )
        if inserted.rowcount == 0:
            raise ForgeError("conflict", "Schema has already been initialized")
        _ensure_tables(db)
    return {"status": "created"}


def schema_version(data_dir: Path, *, upgrade: bool = False) -> dict[str, str]:
    """Report the recorded version or advance it to the head under a write lock."""
    path = data_dir / DATABASE_NAME
    if not path.is_file():
        raise ForgeError("not_found", "Schema has not been initialized")

    mode = "rw" if upgrade else "ro"
    with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode={mode}", uri=True)) as db, db:
        if upgrade:
            db.execute("BEGIN IMMEDIATE")
        if db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'forge_schema'"
        ).fetchone() is None:
            raise ForgeError("not_found", "Schema has not been initialized")

        version, = db.execute("SELECT version FROM forge_schema WHERE singleton = 1").fetchone()
        if not upgrade:
            return {"version": str(version)}
        if version >= SCHEMA_HEAD:
            return {"status": "up_to_date", "version": str(version)}

        _ensure_tables(db)
        db.execute("UPDATE forge_schema SET version = ? WHERE singleton = 1", (SCHEMA_HEAD,))
        return {"status": "upgraded", "version": str(SCHEMA_HEAD)}
