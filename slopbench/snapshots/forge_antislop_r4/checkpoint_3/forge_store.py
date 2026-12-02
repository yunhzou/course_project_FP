"""Persist Forge blueprints and allocations in the local SQLite database."""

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
                created_at TEXT NOT NULL
            )
            """)
        yield db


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

    def get(self, identifier: str) -> dict[str, Any]:
        with _connect(self.data_dir) as db:
            row = db.execute("SELECT * FROM blueprints WHERE uuid = ?", (identifier,)).fetchone()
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


def _allocation(row: sqlite3.Row) -> dict[str, Any]:
    allocation = dict(row)
    allocation["blueprint_name"] = row["blueprint_name"].decode("utf-8", errors="surrogatepass")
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

    def list_allocations(self, assignment: str | None, status: str | None) -> list[dict[str, Any]]:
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
            return [_allocation(row) for row in rows]

    def get(self, identifier: str) -> dict[str, Any]:
        with _connect(self.data_dir) as db:
            row = db.execute("SELECT * FROM allocations WHERE uuid = ?", (identifier,)).fetchone()
            if row is None:
                raise ForgeError("not_found", f"Allocation not found: {identifier}")
            return _allocation(row)

    def bind(self, assignment_id: str, operations: dict[str, str]) -> None:
        """Check allocation existence and assignment occupancy before applying any operation."""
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
            db.executemany(
                """
                UPDATE allocations SET binding_status = ?1, assignment_id = ?2
                WHERE uuid = ?3 AND (binding_status <> ?1 OR assignment_id IS NOT ?2)
                """,
                ((*binding_states[operation], identifier) for identifier, operation in operations.items()),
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
