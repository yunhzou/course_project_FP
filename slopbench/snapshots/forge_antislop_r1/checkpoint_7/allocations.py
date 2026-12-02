"""Expand blueprint requirements and manage allocation records in SQLite."""

import sqlite3
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import revisions
from blueprints import ForgeError

TENANT_ID_REVISION: revisions.Revision = (1, 1)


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
    """Set up storage and serialize the migration for existing databases."""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS allocations (
                uuid TEXT PRIMARY KEY NOT NULL,
                blueprint_name BLOB NOT NULL,
                requirement_set_index INTEGER NOT NULL,
                binding_status TEXT NOT NULL,
                assignment_id TEXT,
                created_at TEXT NOT NULL,
                tenant_id BLOB
            )
            """
        )
        columns = connection.execute("PRAGMA table_info(allocations)").fetchall()
        if all(column[1] != "tenant_id" for column in columns):
            connection.execute("ALTER TABLE allocations ADD COLUMN tenant_id BLOB")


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


def decode_row(row: sqlite3.Row, show_tenant: bool) -> dict[str, Any]:
    record = dict(row)
    record["blueprint_name"] = record["blueprint_name"].decode("utf-8", "surrogatepass")
    tenant_id = record.pop("tenant_id")
    if show_tenant:
        record["tenant_id"] = tenant_id.decode("utf-8", "surrogatepass") if tenant_id is not None else None
    return record


def list_all(
    connection: sqlite3.Connection, assignment: str | None, status: str | None,
    show_tenant: bool = False,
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
    return [decode_row(row, show_tenant) for row in rows]


def get(
    connection: sqlite3.Connection, identifier: str, show_tenant: bool = False
) -> dict[str, Any]:
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        "SELECT * FROM allocations WHERE uuid = ?", (identifier,)
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No allocation has UUID {identifier!r}")
    return decode_row(row, show_tenant)


def bind(
    connection: sqlite3.Connection, payload: object, revision: revisions.Revision = revisions.MIN_REVISION
) -> dict[str, str]:
    """Validate and apply a batch within the caller's transaction scope."""
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Bind input must be a JSON object")

    tenant_id = None
    if "tenant_id" in payload:
        revisions.require(revision, TENANT_ID_REVISION, "tenant_id in allocation bind")
        if not isinstance(payload["tenant_id"], str):
            raise ForgeError("validation_error", "tenant_id must be a string when provided")
        tenant_id = payload["tenant_id"].encode("utf-8", "surrogatepass")

    assignment_id = payload.get("assignment_id")
    operations = payload.get("allocations")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id must be a non-empty string")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations must be a non-empty object")

    for identifier, operation in operations.items():
        if operation not in ("add", "remove"):
            raise ForgeError(
                "invalid_operation", f"Invalid operation for allocation {identifier!r}"
            )

    # Acquire the write lock before checking assignment and allocation state.
    connection.execute("BEGIN IMMEDIATE")
    for identifier in operations:
        row = connection.execute(
            "SELECT 1 FROM allocations WHERE uuid = ?", (identifier,)
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"No allocation has UUID {identifier!r}")

    if "add" in operations.values() and connection.execute(
        """
        SELECT 1 FROM allocations
        WHERE assignment_id = ? AND binding_status = 'bound'
        LIMIT 1
        """,
        (assignment_id,),
    ).fetchone():
        raise ForgeError(
            "duplicate_assignment", f"Assignment {assignment_id!r} already has bound allocations"
        )

    connection.executemany(
        """
        UPDATE allocations
        SET binding_status = :status, assignment_id = :assignment,
            tenant_id = COALESCE(:tenant, tenant_id)
        WHERE uuid = :uuid
          AND (binding_status != 'unbound' OR :status = 'bound' OR :tenant IS NOT NULL)
        """,
        (
            {
                "uuid": identifier,
                "status": "bound" if operation == "add" else "unbound",
                "assignment": assignment_id if operation == "add" else None,
                "tenant": tenant_id,
            }
            for identifier, operation in operations.items()
        ),
    )
    return {"status": "accepted"}


def delete_assignment(connection: sqlite3.Connection, assignment_id: str) -> dict[str, int]:
    cursor = connection.execute(
        "DELETE FROM allocations WHERE assignment_id = ?", (assignment_id,)
    )
    return {"deleted": cursor.rowcount}


def delete_ids(connection: sqlite3.Connection, identifiers: list[str]) -> dict[str, int]:
    """Raise on a missing allocation so the caller rolls back the batch."""
    unique_identifiers = dict.fromkeys(identifiers)
    for identifier in unique_identifiers:
        cursor = connection.execute("DELETE FROM allocations WHERE uuid = ?", (identifier,))
        if not cursor.rowcount:
            raise ForgeError("not_found", f"No allocation has UUID {identifier!r}")
    return {"deleted": len(unique_identifiers)}
