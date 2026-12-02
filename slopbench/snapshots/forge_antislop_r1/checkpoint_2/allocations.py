"""Expand blueprint requirements and persist allocation records in SQLite."""

import sqlite3
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from blueprints import ForgeError


def blueprint_name(payload: object) -> str:
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Allocation input must be a JSON object")

    name = payload.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError(
            "validation_error", "blueprint_name is required and must be a non-empty string"
        )
    return name


def initialize(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS allocations (
            uuid TEXT PRIMARY KEY NOT NULL,
            blueprint_name BLOB NOT NULL,
            requirement_set_index INTEGER NOT NULL,
            binding_status TEXT NOT NULL,
            assignment_id TEXT,
            created_at TEXT NOT NULL
        )
        """
    )


def create(
    connection: sqlite3.Connection, blueprint: dict[str, Any]
) -> list[dict[str, Any]]:
    """Insert the expansion in requirement set order using one timestamp."""
    name = blueprint["name"]
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    records: list[dict[str, Any]] = []
    for index, requirement in enumerate(blueprint["requirement_sets"]):
        copies = 2 if "category=TYPE_A" in requirement.get("capabilities", []) else 1
        for _ in range(copies):
            records.append(
                {
                    "uuid": str(uuid4()),
                    "blueprint_name": name,
                    "requirement_set_index": index,
                    "binding_status": "unbound",
                    "assignment_id": None,
                    "created_at": created_at,
                }
            )

    # Store names with the same encoding as blueprint keys to preserve escaped surrogates.
    encoded_name = name.encode("utf-8", "surrogatepass")
    connection.executemany(
        """
        INSERT INTO allocations (
            uuid, blueprint_name, requirement_set_index,
            binding_status, assignment_id, created_at
        ) VALUES (
            :uuid, :blueprint_name, :requirement_set_index,
            :binding_status, :assignment_id, :created_at
        )
        """,
        ({**record, "blueprint_name": encoded_name} for record in records),
    )
    return records


def decode_row(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    record["blueprint_name"] = record["blueprint_name"].decode("utf-8", "surrogatepass")
    return record


def list_all(
    connection: sqlite3.Connection, assignment: str | None, status: str | None
) -> list[dict[str, Any]]:
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute(
        """
        SELECT * FROM allocations
        WHERE (:assignment IS NULL OR assignment_id = :assignment)
          AND (:status IS NULL OR binding_status = :status)
        ORDER BY created_at, uuid
        """,
        {"assignment": assignment, "status": status},
    )
    return [decode_row(row) for row in rows]


def get(connection: sqlite3.Connection, identifier: str) -> dict[str, Any]:
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        "SELECT * FROM allocations WHERE uuid = ?", (identifier,)
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No allocation has UUID {identifier!r}")
    return decode_row(row)
