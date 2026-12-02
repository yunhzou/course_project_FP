"""Manage the Forge database and persist blueprints, allocations, and units."""

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from forge_errors import ForgeError


@contextmanager
def _connect(data_dir: Path) -> Iterator[sqlite3.Connection]:
    """Open a connection and commit successful writes."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data_dir / "forge.sqlite3")) as db, db:
        db.row_factory = sqlite3.Row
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
        yield db


def _add_column(db: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    """Add a column to an older database, checking again after acquiring the write lock."""
    column_exists = "SELECT 1 FROM pragma_table_info(?) WHERE name = ?"
    if db.execute(column_exists, (table, column)).fetchone() is not None:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(column_exists, (table, column)).fetchone() is None:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _blueprint(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "uuid": row["uuid"],
        "name": row["name"].decode("utf-8", errors="surrogatepass"),
        "requirement_sets": json.loads(row["requirement_sets"]),
        "created_at": row["created_at"],
    }


class BlueprintStore:
    """Store and retrieve blueprint definitions."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def create(self, name: str, requirement_sets: list[dict[str, Any]]) -> dict[str, Any]:
        blueprint = {
            "uuid": str(uuid4()),
            "name": name,
            "requirement_sets": requirement_sets,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        # UTF-8 bytes sort by code point and preserve escaped surrogates in JSON names.
        with _connect(self.data_dir) as db:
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
        with _connect(self.data_dir) as db:
            rows = db.execute("SELECT * FROM blueprints ORDER BY created_at, name, uuid")
            return [_blueprint(row) for row in rows]

    def get(self, identifier: str, *, by_name: bool = False) -> dict[str, Any]:
        column = "name" if by_name else "uuid"
        key = identifier.encode("utf-8", errors="surrogatepass") if by_name else identifier
        with _connect(self.data_dir) as db:
            row = db.execute(f"SELECT * FROM blueprints WHERE {column} = ?", (key,)).fetchone()
            if row is None:
                raise ForgeError("not_found", f"Blueprint not found: {identifier}")
            return _blueprint(row)

    def delete(self, identifier: str) -> int:
        with _connect(self.data_dir) as db:
            deleted = db.execute("DELETE FROM blueprints WHERE uuid = ?", (identifier,))
            if deleted.rowcount == 0:
                raise ForgeError("not_found", f"Blueprint not found: {identifier}")
            return deleted.rowcount

    def delete_names(self, names: list[str]) -> int:
        with _connect(self.data_dir) as db:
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


def _allocation(row: sqlite3.Row, *, include_tenant: bool = False) -> dict[str, Any]:
    allocation = dict(row)
    allocation["blueprint_name"] = row["blueprint_name"].decode("utf-8", errors="surrogatepass")
    tenant_id = allocation.pop("tenant_id")
    if include_tenant:
        allocation["tenant_id"] = (
            tenant_id.decode("utf-8", errors="surrogatepass") if tenant_id is not None else None
        )
    return allocation


def _require_allocations(db: sqlite3.Connection, identifiers: Iterable[str]) -> None:
    missing = [
        identifier
        for identifier in identifiers
        if not identifier
        or db.execute("SELECT 1 FROM allocations WHERE uuid = ?", (identifier,)).fetchone() is None
    ]
    if missing:
        raise ForgeError("not_found", f"Allocations not found: {json.dumps(missing)}")


class AllocationStore:
    """Create, query, bind, and delete persisted allocations."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def create(self, blueprint_name: str) -> list[dict[str, Any]]:
        name_key = blueprint_name.encode("utf-8", errors="surrogatepass")
        with _connect(self.data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            blueprint = db.execute(
                "SELECT requirement_sets FROM blueprints WHERE name = ?", (name_key,)
            ).fetchone()
            if blueprint is None:
                raise ForgeError("not_found", f"Blueprint not found: {blueprint_name}")

            created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            allocations = []
            for index, requirement in enumerate(json.loads(blueprint["requirement_sets"])):
                copies = 2 if "category=TYPE_A" in requirement.get("capabilities", []) else 1
                for _ in range(copies):
                    row = db.execute(
                        """
                        INSERT INTO allocations (
                            uuid, blueprint_name, requirement_set_index,
                            binding_status, assignment_id, created_at
                        ) VALUES (?, ?, ?, 'unbound', NULL, ?)
                        RETURNING *
                        """,
                        (str(uuid4()), name_key, index, created_at),
                    ).fetchone()
                    allocations.append(_allocation(row))
        return allocations

    def list_allocations(
        self, assignment: str | None, status: str | None, *, include_tenant: bool = False
    ) -> list[dict[str, Any]]:
        with _connect(self.data_dir) as db:
            rows = db.execute(
                """
                SELECT * FROM allocations
                WHERE (:assignment IS NULL OR assignment_id = :assignment)
                  AND (:status IS NULL OR binding_status = :status)
                ORDER BY created_at, uuid
                """,
                {"assignment": assignment, "status": status},
            )
            return [_allocation(row, include_tenant=include_tenant) for row in rows]

    def get(self, identifier: str, *, include_tenant: bool = False) -> dict[str, Any]:
        with _connect(self.data_dir) as db:
            row = db.execute("SELECT * FROM allocations WHERE uuid = ?", (identifier,)).fetchone()
            if row is None:
                raise ForgeError("not_found", f"Allocation not found: {identifier}")
            return _allocation(row, include_tenant=include_tenant)

    def bind(self, assignment_id: str, operations: dict[str, str], tenant_id: str | None = None) -> None:
        """Validate and apply the binding atomically, preserving tenant IDs when omitted."""
        with _connect(self.data_dir) as db:
            # Lock out competing writers between the checks and the updates.
            db.execute("BEGIN IMMEDIATE")
            _require_allocations(db, operations)
            if "add" in operations.values() and db.execute(
                """
                SELECT 1 FROM allocations
                WHERE assignment_id = ? AND binding_status = 'bound'
                LIMIT 1
                """,
                (assignment_id,),
            ).fetchone() is not None:
                raise ForgeError("duplicate_assignment", f"Assignment already has allocations: {assignment_id}")

            binding_states = {"add": ("bound", assignment_id), "remove": ("unbound", None)}
            tenant_key = tenant_id.encode("utf-8", errors="surrogatepass") if tenant_id is not None else None
            db.executemany(
                """
                UPDATE allocations
                SET binding_status = ?1, assignment_id = ?2, tenant_id = COALESCE(?3, tenant_id)
                WHERE uuid = ?4 AND (
                    binding_status <> ?1 OR assignment_id IS NOT ?2
                    OR tenant_id IS NOT COALESCE(?3, tenant_id)
                )
                """,
                (
                    (*binding_states[operation], tenant_key, identifier)
                    for identifier, operation in operations.items()
                ),
            )

    def delete_assignment(self, assignment_id: str) -> int:
        """Delete allocations whose current assignment matches."""
        with _connect(self.data_dir) as db:
            return db.execute("DELETE FROM allocations WHERE assignment_id = ?", (assignment_id,)).rowcount

    def delete_ids(self, identifiers: list[str]) -> int:
        """Delete the requested allocations after verifying that every ID exists."""
        with _connect(self.data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            _require_allocations(db, identifiers)
            return db.executemany(
                "DELETE FROM allocations WHERE uuid = ?", ((identifier,) for identifier in identifiers)
            ).rowcount


def _unit(row: sqlite3.Row) -> dict[str, Any]:
    unit = dict(row)
    for field in ("uuid", "category", "manufacturer", "host", "parent_uuid"):
        if unit[field] is not None:
            unit[field] = unit[field].decode("utf-8", errors="surrogatepass")
    unit["module_uuids"] = sorted(json.loads(row["module_uuids"]))
    unit["capacity"] = int(row["capacity"])
    unit["capabilities"] = json.loads(row["capabilities"])
    unit["reserved_capacity"] = unit["capacity"] if unit["status"] == "inactive" else 0
    return unit


class UnitStore:
    """Manage hardware units and their contributions to the active capability ledger."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def create(
        self,
        category: str,
        manufacturer: str,
        host: str,
        capacity: int,
        parent_uuid: str | None,
        capabilities: Iterable[str] = (),
    ) -> dict[str, Any]:
        # Store capacity as decimal text to preserve integers beyond SQLite's 64-bit range.
        # UTF-8 byte ordering matches lexicographic ordering of the input strings.
        values = {
            "uuid": str(uuid4()).encode("ascii"),
            "category": category.encode("utf-8", errors="surrogatepass"),
            "manufacturer": manufacturer.encode("utf-8", errors="surrogatepass"),
            "host": host.encode("utf-8", errors="surrogatepass"),
            "parent_uuid": (
                parent_uuid.encode("utf-8", errors="surrogatepass") if parent_uuid is not None else None
            ),
            "capacity": str(capacity),
            "capabilities": json.dumps(sorted(set(capabilities))),
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        with _connect(self.data_dir) as db:
            row = db.execute(
                """
                INSERT INTO units (
                    uuid, category, manufacturer, host, status,
                    parent_uuid, module_uuids, capacity, created_at, capabilities
                )
                SELECT :uuid, :category, :manufacturer, :host, 'active',
                       :parent_uuid, '[]', :capacity, :created_at, :capabilities
                WHERE :parent_uuid IS NULL OR EXISTS (SELECT 1 FROM units WHERE uuid = :parent_uuid)
                RETURNING *
                """,
                values,
            ).fetchone()
            if row is None:
                raise ForgeError("not_found", f"Parent unit not found: {parent_uuid}")
            return _unit(row)

    def list_units(self, filters: list[tuple[str, str]]) -> list[dict[str, Any]]:
        with _connect(self.data_dir) as db:
            rows = db.execute("SELECT * FROM units ORDER BY host, category, created_at, uuid")
            units = []
            for row in rows:
                unit = _unit(row)
                filter_values = {
                    field: "null" if value is None else str(value)
                    for field, value in unit.items()
                    if not isinstance(value, list)
                }
                if all(filter_values.get(field) == value for field, value in filters):
                    units.append(unit)
            return units

    def get(self, identifier: str) -> dict[str, Any]:
        with _connect(self.data_dir) as db:
            row = db.execute(
                "SELECT * FROM units WHERE uuid = ?",
                (identifier.encode("utf-8", errors="surrogatepass"),),
            ).fetchone()
            if row is None:
                raise ForgeError("not_found", f"Unit not found: {identifier}")
            return _unit(row)

    def transition(self, identifier: str, source: str, target: str) -> dict[str, Any]:
        """Change status only if the unit is still in the expected source state."""
        unit_key = identifier.encode("utf-8", errors="surrogatepass")
        with _connect(self.data_dir) as db:
            row = db.execute(
                "UPDATE units SET status = ? WHERE uuid = ? AND status = ? RETURNING *",
                (target, unit_key, source),
            ).fetchone()
            if row is not None:
                return _unit(row)

            current = db.execute("SELECT status FROM units WHERE uuid = ?", (unit_key,)).fetchone()
            if current is None:
                raise ForgeError("not_found", f"Unit not found: {identifier}")
            raise ForgeError(
                "invalid_transition", f"Cannot change unit {identifier} from {current['status']} to {target}"
            )

    def list_capabilities(self) -> list[str]:
        """Return the union of capabilities contributed by active units."""
        with _connect(self.data_dir) as db:
            rows = db.execute("SELECT capabilities FROM units WHERE status = 'active'")
            return sorted({capability for row in rows for capability in json.loads(row["capabilities"])})
