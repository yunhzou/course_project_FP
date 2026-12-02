"""Expand blueprint requirements and persist allocation records in SQLite."""

import sqlite3
from typing import Any
from uuid import uuid4

from forge_errors import ForgeError
from forge_store import BlueprintStore, name_key, utc_timestamp


ALLOCATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS allocations (
    uuid TEXT PRIMARY KEY,
    blueprint_name BLOB NOT NULL,
    requirement_set_index INTEGER NOT NULL,
    binding_status TEXT NOT NULL,
    assignment_id TEXT,
    created_at TEXT NOT NULL
)
"""
ALLOCATION_COLUMNS = (
    "uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at"
)
AllocationRow = tuple[str, bytes, int, str, str | None, str]


def allocation_record(row: AllocationRow) -> dict[str, Any]:
    uuid, blueprint_name, requirement_set_index, binding_status, assignment_id, created_at = row
    return {
        "uuid": uuid,
        "blueprint_name": blueprint_name.decode("utf-8", errors="surrogatepass"),
        "requirement_set_index": requirement_set_index,
        "binding_status": binding_status,
        "assignment_id": assignment_id,
        "created_at": created_at,
    }


class AllocationStore:
    """Create and discover allocations through an open SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        connection.execute(ALLOCATION_SCHEMA)

    def create(self, blueprint_name: str) -> list[dict[str, Any]]:
        blueprints = BlueprintStore(self.connection)
        with self.connection:
            # Keep the source blueprint stable until all allocations are stored.
            self.connection.execute("BEGIN IMMEDIATE")
            blueprint = blueprints.get_by_name(blueprint_name)
            created_at = utc_timestamp()
            encoded_name = name_key(blueprint_name)
            rows: list[AllocationRow] = []
            for index, requirement in enumerate(blueprint["requirement_sets"]):
                count = 2 if "category=TYPE_A" in requirement.get("capabilities", []) else 1
                rows.extend(
                    (str(uuid4()), encoded_name, index, "unbound", None, created_at)
                    for _ in range(count)
                )
            self.connection.executemany(
                f"INSERT INTO allocations ({ALLOCATION_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
        return [allocation_record(row) for row in rows]

    def list_all(
        self, assignment: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            f"""
            SELECT {ALLOCATION_COLUMNS} FROM allocations
            WHERE (:assignment IS NULL OR assignment_id = CAST(:assignment AS TEXT))
              AND (:status IS NULL OR binding_status = CAST(:status AS TEXT))
            ORDER BY created_at, uuid
            """,
            {
                field: value.encode("utf-8", errors="surrogatepass") if value is not None else None
                for field, value in (("assignment", assignment), ("status", status))
            },
        )
        return [allocation_record(row) for row in rows]

    def get(self, identifier: str) -> dict[str, Any]:
        row = self.connection.execute(
            f"SELECT {ALLOCATION_COLUMNS} FROM allocations WHERE uuid = CAST(? AS TEXT)",
            (identifier.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Allocation not found: {identifier}")
        return allocation_record(row)
